"""Agent 知识处理层。把 MinerU 物理页块切为可引用的条款片段，保留卷内与原件页码。"""
import argparse
import json
import re
from html import unescape
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__:
    from .archive_loader import load_document
else:
    from archive_loader import load_document

BACKEND = Path(__file__).resolve().parents[2]
CLAUSE = re.compile(r"^(\d{1,2}[.．]\d{1,2}[.．]\d{1,3})(?![\d.．])")
SECTION = re.compile(r"^\d{1,2}[.．]\d{1,2}(?![.．\d])\s*[^\d\s]")
ITEM = re.compile(r"^(\d{1,2})(?:\s+|[、）)])(?=\D)")
SKIP = {"header", "footer", "page_number"}


def source_directory(document_id):
    """复用已核验的最近一次页记录，首次运行时通过 COS 加载一次。"""
    root = BACKEND / "tmp" / f"document-{document_id}"
    sources = sorted(p.parent for p in root.glob("*/pages.jsonl"))
    if sources:
        return sources[-1]
    from datetime import datetime
    output = root / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    load_document(document_id, output)
    return output


def block_text(block):
    """从正文、列表、表格及图注取字，保留表格行列边界，忽略页眉与装饰。"""
    kind = block.get("type")
    if kind in SKIP:
        return ""
    fields = {"table": ("table_caption", "table_body", "table_footnote"),
              "image": ("image_caption", "image_footnote"), "chart": ("chart_caption", "chart_footnote"),
              "list": ("list_items",)}.get(kind, ("text",))
    lines = []
    for key in fields:
        value = block.get(key, "")
        if isinstance(value, list):
            value = "\n".join(str(x) for x in value)
        if value:
            value = re.sub(r"</t[dh]>", " | ", str(value), flags=re.I)
            value = re.sub(r"</tr>", "\n", value, flags=re.I)
            lines.append(unescape(re.sub(r"<[a-zA-Z/][^>]*>", "", value)).strip())
    return "\n".join(lines).strip()


def pieces(text, limit=320):
    """优先在句末或表格行尾切开过长块，每次消费的字符均进入一个片段。"""
    while len(text) > limit:
        split = max(text.rfind(c, limit // 2, limit) for c in "。；！？\n")
        stop = limit if split < 0 else split + 1
        yield text[:stop].strip()
        text = text[stop:].lstrip()
    if text:
        yield text


def split_pages(pages):
    """随页序保留父条条件和子项，段落来源与父条来源分别记录。"""
    clause, parent, item, context_page, context_volume, context_local = "", "", None, None, None, None
    commentary = False
    for page in pages:
        physical = page["pdf_page"]
        volume = page.get("data_id", str(page["document_id"]))
        local = page.get("volume_page", physical)
        for pos, block in enumerate(page["blocks"]):
            text = block_text(block)
            if not text:
                continue
            match = CLAUSE.match(text) if block["type"] == "text" else None
            if match:
                clause, parent = match.group(1).replace("．", "."), text
                item, commentary = None, False
                context_page, context_volume, context_local = physical, volume, local
            elif text.rstrip("：:") == "条文说明":
                commentary, item = True, None
                continue  # 此标题只改变后文属性，独立向量没有可引用的正文。
            elif SECTION.match(text) or (block.get("text_level") and not ITEM.match(text)):
                clause, parent, item, context_page, commentary = "", "", None, None, False
            elif clause and ITEM.match(text):
                item = ITEM.match(text).group(1)
            for offset, piece in enumerate(pieces(text)):
                # 父条原文在另一个片段中完整保存，这里附短引文及可回查页号。
                context = parent[:128] if clause and not match else ""
                yield dict(chunk_id=f"{page['document_id']}:{page['sha256']}:{physical}:{pos}:{offset}",
                           document_id=page["document_id"], source_sha256=page["sha256"], data_id=volume,
                           volume_page=local, pdf_page=physical, clause=clause or None, item=item,
                           commentary=commentary, context_pdf_page=context_page if context else None,
                           context_data_id=context_volume if context else None,
                           context_volume_page=context_local if context else None,
                           context=context, text=piece)


def write_chunks(source):
    """将完整页记录逐页切分，成功后原子发布 chunks.jsonl。"""
    target = source / "chunks.jsonl"
    with NamedTemporaryFile(dir=source, mode="w", encoding="utf-8", delete=False) as out:
        temp = Path(out.name)
        try:
            with (source / "pages.jsonl").open(encoding="utf-8") as pages:
                count = 0
                for chunk in split_pages(map(json.loads, pages)):
                    out.write(json.dumps(chunk, ensure_ascii=False) + "\n")
                    count += 1
            if not count:
                raise ValueError("文档没有可切分的正文")
            out.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)
    return target, count


def main():
    """IDEA 右键运行示例，默认切分文档 10 的全本页记录。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--document-id", type=int, default=10)
    args = parser.parse_args()
    path, count = write_chunks(source_directory(args.document_id))
    print(f"文档 {args.document_id} 已生成 {count} 个片段：{path}")


if __name__ == "__main__":
    main()
