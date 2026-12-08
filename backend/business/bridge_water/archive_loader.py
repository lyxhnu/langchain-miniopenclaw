"""Agent 知识接入层。按文档主键从私有 COS 读取已归档的 PDF 和 MinerU ZIP。"""

import argparse
import hashlib
import json
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

from dotenv import load_dotenv
from pypdf import PdfReader
from qcloud_cos import CosConfig, CosS3Client
from qcloud_cos.cos_exception import CosClientError, CosServiceError

# 模块启动时按包导入；直接运行此文件时，Python 将脚本所在目录加入搜索路径。
if __package__:
    from .repository import WaterUnavailable, find_archived_document
else:
    from repository import WaterUnavailable, find_archived_document


def cos_storage():
    """从 mini 的环境变量创建腾讯云客户端，返回客户端与完整桶名。"""
    config = CosConfig(
        Region=os.environ["TENCENT_COS_REGION"],
        SecretId=os.environ["TENCENT_COS_SECRET_ID"],
        SecretKey=os.environ["TENCENT_COS_SECRET_KEY"],
        Token=os.getenv("TENCENT_COS_SESSION_TOKEN") or None,
        Scheme="https",
    )
    return CosS3Client(config), os.environ["TENCENT_COS_BUCKET"]


def download(client, bucket, key, path):
    """用 client 从 bucket 读取对象 key，流式写到 path，并返回实际字节的 SHA-256。"""
    body = client.get_object(Bucket=bucket, Key=key)["Body"]
    digest = hashlib.sha256()
    with closing(body.get_raw_stream()) as stream, path.open("wb") as output:
        for data in iter(lambda: stream.read(256 * 1024), b""):
            digest.update(data)
            output.write(data)
    return digest.hexdigest()


def read_archive(archive, doc, page_count):
    """从 archive 读取正文及有序页块，按原 PDF 的 page_count 校验页码，用 doc 标记来源。"""
    with ZipFile(archive) as bundle:
        # 只读取需要的成员，图片仍保存在 ZIP；Markdown 中保留原始相对路径。
        markdown = bundle.read("full.md").decode("utf-8-sig")
        layout = json.loads(bundle.read("layout.json"))
        lists = [n for n in bundle.namelist() if n.endswith("_content_list.json") or n == "content_list.json"]
        if len(lists) != 1 or not markdown.strip():
            raise ValueError("归档缺少正文或唯一的页块清单")
        blocks = json.loads(bundle.read(lists[0]))

    if page_count < 1 or [p["page_idx"] for p in layout["pdf_info"]] != list(range(page_count)):
        raise ValueError("归档的完整物理页序与原 PDF 不符")
    pages = [dict(document_id=doc["id"], sha256=doc["sha256"], pdf_page=i + 1,
                  printed_page=None, blocks=[]) for i in range(page_count)]
    for block in blocks:
        index = block["page_idx"]
        if type(index) is not int or not 0 <= index < page_count:
            raise ValueError(f"内容块的 page_idx 越界：{index}")
        # 保留 text、table_body、图片引用等原始字段，页内顺序沿用 MinerU。
        pages[index]["blocks"].append(block)
    return markdown, pages


def read_volumes(client, bucket, doc, work, count):
    """按归档清单逐卷下载并核对页序，把卷内页号转换为原 PDF 物理页码。"""
    path = work / "volumes.json"
    download(client, bucket, doc["result_key"], path)
    index = json.loads(path.read_text(encoding="utf-8"))
    if (index["version"] != 1 or index["sourceSha256"] != doc["sha256"]
            or index["batchId"] != doc["mineru_batch_id"] or index["totalPages"] != count):
        raise ValueError("归档清单与数据库批次或原件不符")
    prefix = doc["result_key"].rsplit("/", 1)[0]
    texts, pages = [], []
    for number, part in enumerate(index["parts"], 1):
        data_id = f"{doc['id']}-{number:03d}"
        start, end = part["startPage"], part["endPage"]
        name = data_id + ".zip"
        if (part["dataId"] != data_id or part["partNo"] != number or part["file"] != name
                or start != len(pages) + 1 or not start <= end <= count):
            raise ValueError("结果卷标识或原件页码不连续")
        download(client, bucket, prefix + "/" + name, work / name)
        text, local_pages = read_archive(work / name, doc, end - start + 1)
        texts.append(text)
        for page in local_pages:
            local = page["pdf_page"]
            page.update(data_id=data_id, volume_page=local, pdf_page=start + local - 1)
            pages.append(page)
    if len(pages) != count:
        raise ValueError("结果卷未覆盖整份 PDF")
    return "\n\n".join(texts), pages


def load_document(document_id, output, *, expected_attempt=None):
    """加载 backend/.env，按 document_id 查原件与归档键，核对后发布到新目录 output。"""
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    doc = find_archived_document(document_id)
    if not doc or (doc["upload_status"], doc["parse_status"]) != ("READY", "SUCCEEDED"):
        raise ValueError(f"文档 {document_id} 不存在或尚未完成归档")
    if expected_attempt is not None and doc["parse_attempt"] != expected_attempt:
        raise ValueError("归档尝试已更新")
    if not doc["object_key"] or not doc["result_key"] or not doc["sha256"]:
        raise ValueError("文档缺少原件键、归档键或指纹")
    if output.exists():
        raise FileExistsError(f"输出目录已存在，请指定新目录：{output}")
    client, bucket = cos_storage()
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        work = Path(tmp) / "document"
        work.mkdir(mode=0o700)
        sha256 = download(client, bucket, doc["object_key"], work / "original.pdf")
        if sha256 != doc["sha256"]:
            raise ValueError("原件 SHA-256 与文档记录不一致")
        with (work / "original.pdf").open("rb") as source:
            count = len(PdfReader(source).pages)
        if doc["result_key"].endswith("/volumes.json"):
            markdown, pages = read_volumes(client, bucket, doc, work, count)
        else:
            download(client, bucket, doc["result_key"], work / "result.zip")
            markdown, pages = read_archive(work / "result.zip", doc, count)
        (work / "full.md").write_text(markdown, encoding="utf-8")
        with (work / "pages.jsonl").open("w", encoding="utf-8") as dest:
            for page in pages:
                dest.write(json.dumps(page, ensure_ascii=False) + "\n")
        # 两个对象下载完整、指纹和页码校验通过后，才对外发布整个目录。
        work.rename(output)
    return count


def main():
    """IDEA 右键运行默认加载文档 10；命令行可指定文档主键和输出目录。"""
    # 在这里修改示例参数。按源码位置定位 backend/tmp，IDEA 的工作目录可以任意选择。
    example_document_id = 10
    output_root = Path(__file__).resolve().parents[2] / "tmp"

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("document_id", nargs="?", type=int, default=example_document_id,
                        help=f"mineru_document 主键，默认 {example_document_id}")
    parser.add_argument("--output", type=Path, help="本次读包结果的新目录，默认在 backend/tmp 下按文档和时间创建")
    args = parser.parse_args()
    output = args.output
    if output is None:
        run_time = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        output = output_root / f"document-{args.document_id}" / run_time
    try:
        count = load_document(args.document_id, output)
    except CosServiceError as exc:
        parser.exit(1, f"COS 读取失败：{exc.get_error_code()}\n")
    except CosClientError:
        parser.exit(1, "COS 客户端读取失败，请检查网络和配置\n")
    except (ValueError, OSError, KeyError, BadZipFile, WaterUnavailable) as exc:
        parser.exit(1, f"文档读取失败：{exc}\n")
    print(f"文档 {args.document_id} 已保存，共 {count} 个物理页。输出目录 {output}")


if __name__ == "__main__":
    main()
