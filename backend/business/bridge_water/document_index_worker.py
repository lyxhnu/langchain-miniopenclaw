"""Agent 知识接入任务入口。消费 Java 归档事件并报告实测进度，Milvus 可见且已登记后确认。"""
import json
import logging
import os
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from pathlib import Path

import pika
from dotenv import load_dotenv

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from business.bridge_water.document_indexing import BACKEND, index_document

QUEUE = "rag.document.index.queue"
REPORT_EXCHANGE = "rag.document.index.report.exchange"
REPORT_KEY = "rag.document.index.report"
REPORT_TIMEOUT = 10
REPORT_STATES = {"accepted", "busy", "ready", "failed", "stale"}
LOG = logging.getLogger("rag.index")


class CallbackUnavailable(Exception):
    """暂时无法确认 Java 已保存状态，必须保留原任务。"""


class OwnershipLost(Exception):
    """当前版本已失效或已由另一进程接手。"""


def decode_event(body):
    """校验跨语言 JSON 契约，拒绝布尔值、负数和缺少版本的消息。"""
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("归档消息应为对象")
    keys = ("document_id", "parse_attempt")
    if any(type(data.get(key)) is not int or data[key] <= 0 for key in keys):
        raise ValueError("文档与尝试号必须为正整数")
    if data["document_id"] >= 2 ** 63 or data["parse_attempt"] >= 2 ** 31:
        raise ValueError("文档或尝试号超出数据库范围")
    return data["document_id"], data["parse_attempt"]


class IndexReports:
    """复用 worker 的 RabbitMQ 连接，在独立 channel 上按 correlation_id 收取回执。"""

    def __init__(self, connection):
        """声明仅此连接可消费的临时回复队列。"""
        self.connection = connection
        self.channel = connection.channel()
        self.channel.confirm_delivery()
        self.queue = self.channel.queue_declare(queue="", exclusive=True).method.queue
        self.pending = {}
        self.channel.basic_consume(self.queue, on_message_callback=self.receive, auto_ack=True)

    def receive(self, _channel, _method, properties, body):
        """完成匹配的请求。已超时或重复的回执可以丢弃。"""
        reply = self.pending.pop(properties.correlation_id, None)
        if reply is not None:
            reply.set_result(body)

    def send(self, body):
        """在 AMQP 线程投递回执并等 Java 处理结果，失败时保留索引任务。"""
        correlation_id = uuid.uuid4().hex
        reply = Future()

        def publish():
            """RabbitMQ channel 和待接收表由连接线程操作。"""
            self.pending[correlation_id] = reply
            self.connection.call_later(REPORT_TIMEOUT, lambda: self.pending.pop(correlation_id, None))
            try:
                self.channel.basic_publish(
                    REPORT_EXCHANGE, REPORT_KEY, json.dumps(body).encode("utf-8"), mandatory=True,
                    properties=pika.BasicProperties(content_type="application/json",
                                                    reply_to=self.queue, correlation_id=correlation_id,
                                                    expiration=str(REPORT_TIMEOUT * 1000)))
            except pika.exceptions.AMQPError as exc:
                self.pending.pop(correlation_id, None)
                reply.set_exception(exc)

        try:
            self.connection.add_callback_threadsafe(publish)
            state = json.loads(reply.result(timeout=REPORT_TIMEOUT))
            if isinstance(state, str) and state in REPORT_STATES:
                return state
        except (TimeoutError, ValueError, pika.exceptions.AMQPError) as exc:
            raise CallbackUnavailable(type(exc).__name__) from None
        raise CallbackUnavailable("Java 未确认索引状态")


def process_job(document_id, attempt, reports):
    """领取文档并保存每段进度，返回 ack 或 reject，由连接线程确认。"""
    owner = uuid.uuid4().hex

    def report(stage, **fields):
        """将同一个归档版本和领取编号附在所有阶段上。"""
        return reports.send(dict(documentId=document_id, parseAttempt=attempt, owner=owner, stage=stage, **fields))

    state = report("CLAIM")
    while state == "busy":
        time.sleep(8)
        state = report("CLAIM")
    if state != "accepted":
        return "reject" if state == "failed" else "ack"

    stopped, lost = threading.Event(), threading.Event()

    def renew():
        """长文件的单次 I/O 也可能耗时，租约与编码进度分别刷新。"""
        while not stopped.wait(25):
            try:
                if report("HEARTBEAT") != "accepted":
                    lost.set()
                    return
            except CallbackUnavailable:
                LOG.warning("索引续租暂未确认 document=%s", document_id)

    heartbeat = threading.Thread(target=renew, daemon=True)
    heartbeat.start()
    last_stage, last_time = "", 0.0

    def progress(stage, done, total):
        """阶段切换、结束和每三秒更新一次真实片段数，避免每批都写数据库。"""
        nonlocal last_stage, last_time
        if lost.is_set():
            raise OwnershipLost()
        now = time.monotonic()
        if stage != last_stage or done == total or now - last_time >= 3:
            if report(stage, done=done, total=total) != "accepted":
                raise OwnershipLost()
            last_stage, last_time = stage, now

    try:
        for trial in range(3):
            try:
                total, fingerprint = index_document(document_id, attempt, progress)
                result = report("READY", done=total, total=total, fingerprint=fingerprint)
                if result in {"accepted", "ready"}:
                    LOG.info("已入库 document=%s attempt=%s chunks=%s", document_id, attempt, total)
                return "reject" if result == "failed" else "ack"
            except OwnershipLost:
                return "ack"
            except CallbackUnavailable:
                raise
            except Exception as exc:
                kind = type(exc).__name__
                LOG.warning("索引步骤失败 document=%s attempt=%s stage=%s type=%s try=%s",
                            document_id, attempt, last_stage or "LOADING", kind, trial + 1)
                if trial == 2 or isinstance(exc, (ValueError, KeyError)):
                    reason = f"{last_stage or 'LOADING'} 失败（{kind}），请核对归档和服务后重传同一 PDF。"
                    result = report("FAILED", error=reason)
                    return "reject" if result in {"accepted", "failed"} else "ack"
                time.sleep(2 ** trial)
    finally:
        stopped.set()
        heartbeat.join()


def consume(params):
    """AMQP 心跳由连接线程维护。工作线程完成后把 ACK 或死信拒绝投回原 channel。"""
    with pika.BlockingConnection(params) as connection, ThreadPoolExecutor(max_workers=1) as pool:
        channel = connection.channel()
        channel.queue_declare(queue=QUEUE, passive=True)
        channel.basic_qos(prefetch_count=1)
        reports = IndexReports(connection)

        def handle(ch, method, properties, body):
            """每次仅派发一个合法任务，坏 JSON 直接进入该队列的 DLQ。"""
            try:
                document_id, attempt = decode_event(body)
            except (ValueError, UnicodeError):
                ch.basic_reject(method.delivery_tag, requeue=False)
                return

            def work():
                """保留通信失败的交付；连接中断时由 broker 自动重投未确认的任务。"""
                try:
                    outcome = process_job(document_id, attempt, reports)
                except Exception as exc:
                    LOG.warning("任务暂未确认 document=%s type=%s", document_id, type(exc).__name__)
                    time.sleep(5)
                    outcome = "retry"

                def settle():
                    """只在投递消息的原 channel 上确认该 delivery tag。"""
                    if ch.is_open:
                        if outcome == "ack":
                            ch.basic_ack(method.delivery_tag)
                        else:
                            ch.basic_reject(method.delivery_tag, requeue=outcome == "retry")
                try:
                    connection.add_callback_threadsafe(settle)
                except pika.exceptions.ConnectionWrongStateError:
                    pass

            pool.submit(work)

        channel.basic_consume(QUEUE, on_message_callback=handle, auto_ack=False)
        LOG.info("正在监听 %s", QUEUE)
        channel.start_consuming()


def main():
    """IDEA 使用 miniopen 右键运行；默认加载 backend/.env，监听 Java 声明的固定索引队列。"""
    load_dotenv(BACKEND / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("pika").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    params = pika.URLParameters(os.environ["RAG_AMQP_URL"])
    params.heartbeat = 60
    params.blocked_connection_timeout = REPORT_TIMEOUT
    while True:
        try:
            consume(params)
        except (pika.exceptions.AMQPError, OSError) as exc:
            LOG.warning("AMQP 暂不可用，五秒后重连：%s", type(exc).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()
