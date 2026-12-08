"""Agent 数据访问层。按主键只读查询本机开发库的水位预警、观测和文档归档记录。"""

import os
from contextlib import contextmanager


# 水位数据源异常。由仓储转换驱动或连接问题，供工具输出友好提示。
class WaterUnavailable(Exception):
    pass


# 以预警为主表。即使井孔观测或测点缺失，两次 LEFT JOIN 仍保留预警快照。
# observation_id 是预警当时引用的编号，linked_observation_id 用来判断今天能否找到该观测。
WARNING_SQL = """
    SELECT w.id AS warning_id, w.level, w.stage, w.warning_time,
           w.wellhole_data, w.ground_avg_data, w.mud_surface_data, w.difference_data,
           w.wellhole_id AS observation_id, s.id AS linked_observation_id,
           s.collect_time, s.create_time AS observation_created_at, s.data AS observed_water, s.point_id,
           p.name AS well_no, NULLIF(TRIM(p.unit), '') AS unit
    FROM sensor_stage_warning AS w
    LEFT JOIN sensor_stage AS s ON s.id = w.wellhole_id
    LEFT JOIN point AS p ON p.point_id = s.point_id AND p.data_type = '5'
    WHERE w.id = %s
"""


def is_configured() -> bool:
    """判断 Python 环境是否提供数据库账号，普通会话无需建立连接。"""
    return bool(os.getenv("BRIDGE_WATER_DB_USER"))


def _connection_options() -> dict:
    """读取 Python 环境中的 MySQL 连接参数，仅允许本机水位开发库。"""
    user = os.getenv("BRIDGE_WATER_DB_USER")
    if not user:
        raise WaterUnavailable("缺少 BRIDGE_WATER_DB_USER，请检查 backend/.env。")
    host = os.getenv("BRIDGE_WATER_DB_HOST", "127.0.0.1")
    database = os.getenv("BRIDGE_WATER_DB_NAME", "zhangjinggao_dev")
    if host not in {"localhost", "127.0.0.1"} or database != "zhangjinggao_dev":
        raise WaterUnavailable("仅支持本机 zhangjinggao_dev 开发库。")
    try:
        port = int(os.getenv("BRIDGE_WATER_DB_PORT", "3306"))
    except ValueError:
        raise WaterUnavailable("BRIDGE_WATER_DB_PORT 应为 1 至 65535 的整数。") from None
    if not 1 <= port <= 65535:
        raise WaterUnavailable("BRIDGE_WATER_DB_PORT 应为 1 至 65535 的整数。")
    return dict(host=host, port=port, database=database, user=user,
                password=os.getenv("BRIDGE_WATER_DB_PASSWORD", ""))


@contextmanager
def _read_cursor():
    """在一次查询期间复用只读事务，退出时释放连接并统一映射驱动异常。"""
    try:
        import pymysql
        from pymysql.cursors import DictCursor
    except ImportError as exc:
        raise WaterUnavailable("当前环境缺少水位查询驱动 PyMySQL。") from exc
    try:
        with pymysql.connect(
            **_connection_options(),
            charset="utf8mb4", cursorclass=DictCursor,
            connect_timeout=3, read_timeout=5, write_timeout=5,
        ) as connection, connection.cursor() as cursor:
            # 预警和文档查询统一使用数据库只读事务。
            cursor.execute("START TRANSACTION READ ONLY")
            yield cursor
    except (pymysql.MySQLError, OSError, ValueError) as exc:
        raise WaterUnavailable("水位开发库查询失败，请检查本机连接及只读账号配置。") from exc


def find_archived_document(document_id: int) -> dict | None:
    """按 document_id 只读归档状态、两份 COS 对象键及原件指纹，查不到时返回 None。"""
    with _read_cursor() as cursor:
        cursor.execute("""
            SELECT id, object_key, result_key, sha256, upload_status, parse_status, mineru_batch_id, parse_attempt
            FROM mineru_document WHERE id = %s
        """, (document_id,))
        return cursor.fetchone()


_PUBLISHED_DOCUMENTS = """FROM mineru_document WHERE parse_status = 'SUCCEEDED'
                          AND (index_status = 'READY' OR index_status IS NULL)"""


def searchable_document_ids(document_id=None):
    """查询可参与 Dense 召回的文档 ID。

    参数 document_id 缺省时读取所有已发布文档，指定时检查这一份的发布状态。
    返回文档 ID 列表，包含迁移前手工入库的已解析文档。
    """
    sql = "SELECT id " + _PUBLISHED_DOCUMENTS
    args = ()
    if document_id is not None:
        sql += " AND id = %s"
        args = (document_id,)
    with _read_cursor() as cursor:
        cursor.execute(sql, args)
        return [row["id"] for row in cursor.fetchall()]


def searchable_document_versions(sources):
    """查询混合召回所需的已发布片段版本。

    参数 sources 是允许参与召回的公开规范原件指纹集合。
    按文档 ID 顺序返回 (文档 ID, 片段 SHA-256)，旧版手工入库文档的片段指纹可为空。
    """
    hashes = sorted(sources)
    placeholders = ", ".join("%s" for _ in hashes)
    with _read_cursor() as cursor:
        cursor.execute("SELECT id, indexed_chunks_sha256 " + _PUBLISHED_DOCUMENTS
                       + f" AND sha256 IN ({placeholders}) ORDER BY id", hashes)
        return [(int(row["id"]), row["indexed_chunks_sha256"]) for row in cursor.fetchall()]


def find_warning(warning_id: int) -> dict | None:
    """按主键查询详情，卡片首问只访问一次数据库。"""
    with _read_cursor() as cursor:
        cursor.execute(WARNING_SQL, (warning_id,))
        return cursor.fetchone()


# 比较前后采样时排除同一采集时刻的多份记录；相同采集特征由相关预警查询单独展示。
_OBSERVATIONS = """
    SELECT id AS observation_id, collect_time, create_time AS created_at, data AS water
    FROM sensor_stage
    WHERE point_id = %s AND data_type = '5' AND data IS NOT NULL
"""
_PREVIOUS = _OBSERVATIONS + " AND collect_time < %s ORDER BY collect_time DESC, id DESC LIMIT 1"
_NEXT = _OBSERVATIONS + " AND collect_time > %s ORDER BY collect_time ASC, id ASC LIMIT 1"
_AT_WARNING = _OBSERVATIONS + """
    AND collect_time <= %s AND create_time <= %s
    ORDER BY collect_time DESC, create_time DESC, id DESC LIMIT 1
"""

# 直接引用同一 ID 的预警始终纳入；同测点、同采集时间、同读数仅能作为同源线索。
_RELATED = """
    SELECT w.id AS warning_id, w.wellhole_id AS observation_id, w.warning_time
    FROM sensor_stage_warning AS w
    WHERE w.level = '1' AND w.id <> %s
      AND (w.wellhole_id = %s OR w.wellhole_id IN (
          SELECT id FROM sensor_stage
          WHERE point_id = %s AND data_type = '5' AND collect_time = %s AND data = %s
      ))
    ORDER BY CASE WHEN w.warning_time <= %s THEN 0 WHEN w.warning_time IS NULL THEN 2 ELSE 1 END,
             CASE WHEN w.warning_time <= %s THEN w.warning_time END DESC,
             w.warning_time ASC, w.id DESC LIMIT 6
"""


def find_trigger_context(warning_id: int) -> tuple | None:
    """以同一数据库快照关联目标、相邻采样和最多五条其他预警，并保留截断标志。"""
    with _read_cursor() as cursor:
        cursor.execute(WARNING_SQL, (warning_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        observations = {}
        point, collected, warned = row["point_id"], row["collect_time"], row["warning_time"]
        if point is not None and collected is not None:
            for name, sql in (("previous", _PREVIOUS), ("next", _NEXT)):
                cursor.execute(sql, (point, collected))
                observations[name] = cursor.fetchone()
        if point is not None and warned is not None:
            cursor.execute(_AT_WARNING, (point, warned, warned))
            observations["latest_at_warning"] = cursor.fetchone()
        related = []
        if row["observation_id"] is not None:
            # 优先返回报警时已经生成的最近记录，再补最近的后续记录，避免后续重复报警挤掉历史证据。
            cursor.execute(_RELATED, (warning_id, row["observation_id"], point, collected,
                                      row["observed_water"], warned, warned))
            related = list(cursor.fetchall())
        return row, observations, related[:5], len(related) > 5
