from __future__ import annotations

import argparse
import json
import os
import re
import smtplib
import ssl
import sys
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen
from fastapi import FastAPI, BackgroundTasks, Request as FastRequest
from dotenv import load_dotenv
import concurrent.futures
import base64
import tempfile
import pymupdf as fitz

FROWANG_BASE_URL = "https://frowang.com/paper-api"
PAPER_LIBRARY_URL = f"{FROWANG_BASE_URL}/api/v1/papers/library"
DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-v4-flash"
ADVERTISEMENT = (
    '本解读由frowang.com的AI系统生成,仅供辅助参考,请以原文为准。'
    'frowang.com 提供超越Zotero的论文阅读体验,通过API key与本地agent结合,'
    'frowang.com还可以帮助您自动化管理文献,进行文献综述,'
    '详情请参考:https://tcntq9hul3ff.feishu.cn/wiki/I0A8w7uNvi2LyFkKoOycVe1Gn7b?from=from_copylink。'
    '目前内测阶段使用免费，需要邀请码请在公众号后台私信。'
)


@dataclass
class PaperTask:
    title: str
    paper_id: str
    ocr_markdown_url: str
    summary_report_url: str
    pdf_url: str
    layout_url: str
    raw: dict[str, Any]

load_dotenv()
def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"缺少环境变量：{name}")
    return value


def request_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: int = 150,
) -> dict[str, Any]:
    data = None
    request_headers = headers.copy() if headers else {}
    request_headers.setdefault(
    "User-Agent", 
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")

    req = Request(url, data=data, headers=request_headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"请求失败 {exc.code}: {url}\n{detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"网络请求失败：{url}\n{exc}") from exc


def request_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 150,
) -> str:
    request_headers = headers.copy() if headers else {}
    request_headers.setdefault(
    "User-Agent", 
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
    
    req = Request(url, headers=headers or {}, method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"请求失败 {exc.code}: {url}\n{detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"网络请求失败：{url}\n{exc}") from exc

def request_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 150,
) -> bytes:
    request_headers = headers.copy() if headers else {}

    request_headers.setdefault(
    "User-Agent", 
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
    req = Request(url, headers=request_headers or {}, method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            return resp.read() #直接返回了字符串（str）
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"请求失败 {exc.code}: {url}\n{detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"网络请求失败：{url}\n{exc}") from exc

    
def extract_title_from_webhook_payload(payload: dict[str, Any]) -> str:
    """兼容 Make webhook 里的 data.fields[].value 输入。"""
    fields = payload.get("data", {}).get("fields", [])
    values = [str(item.get("value", "")).strip() for item in fields if item.get("value")]
    if values:
        return values[0]

    title = payload.get("title") or payload.get("paper_title")
    if title:
        return str(title).strip()

    raise ValueError("没有在 webhook payload 中找到论文标题")


def load_title(input_data) -> str: #args:arguments 参数；Namespace（类字典）：一个包含命令行参数的命名空间对象。
    """
    决定本次运行要处理哪篇论文。
    """
    if isinstance(input_data,dict):
        return extract_title_from_webhook_payload(input_data)
    
    elif isinstance(input_data,argparse.Namespace):
        if input_data.payload_json:
            payload = json.loads(Path(input_data.payload_json).read_text(encoding="utf-8")) #json.loads() 是 Python 里用来把 JSON 格式的字符串，转换成 Python 的字典或列表的函数。
            return extract_title_from_webhook_payload(payload)

        if input_data.title:
            return input_data.title.strip()

    raise ValueError("请传入论文标题，或使用 --payload-json 指定 webhook JSON 文件")



def crop_figures_and_tables(
    pdf_bytes: bytes, layout_json_data: str | list | dict , temp_dir: Path
) -> list[dict]:
    layout_data = (
        json.loads(layout_json_data)
        if isinstance(layout_json_data, str)
        else layout_json_data
    )
    

    # 兼容 MinerU 的 pdf_info 结构
    raw_blocks = []
    if isinstance(layout_data, dict):
        # 选出pdf_info
        pages_list = layout_data.get("pdf_info", [])
        if not pages_list:
            pages_list = layout_data.get("layout_dets", [layout_data])
    elif isinstance(layout_data, list):
        pages_list = layout_data
    else:
        pages_list = []

    # 提取所有区块，并补齐页码
    for item in pages_list:
        if isinstance(item, dict):
            page_num = item.get("page_idx", item.get("page_no", 0))
            sub_blocks = (
                item.get("para_blocks")
                or item.get("blocks")
                or item.get("layout_dets")
            )
            if isinstance(sub_blocks, list):
                for sub in sub_blocks:
                    if isinstance(sub, dict):
                        if "page_idx" not in sub:
                            sub["page_idx"] = page_num
                        raw_blocks.append(sub)
            else:
                raw_blocks.append(item)

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    cropped_images = []
    for idx, block in enumerate(raw_blocks):  #enumerate用于同时获取索引和元素
        block_type = str(block.get("type", block.get("category_type", ""))).lower() #lower:统一小写
        if block_type in ["table", "image", "figure"]:
            page_num = block.get("page_idx", block.get("page_no", 0))
            #dict.get(key, default) 若key不存在，则返回default默认值；先找page_idx，若不存在去找page_no，乳如果也没有就返回0
            bbox = block.get("bbox") #bbox:bounding box
            if not bbox or page_num >= len(doc):
                continue
            page = doc[page_num]
            rect = fitz.Rect(bbox[0], bbox[1], bbox[2], bbox[3])
            pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), clip=rect)
            #get_pixmap()：将该页面（或其中一部分）渲染为“像素图”（Pixmap）;fitz.Matrix(2.0, 2.0) 创建一个缩放2倍矩阵
            img_name = f"{block_type}_{idx + 1}_p{page_num + 1}.png"
            img_path = temp_dir / img_name
            pix.save(img_path)

            

            cropped_images.append(
                {
                    "name": img_name,
                    "type": block_type,
                    "page": page_num + 1,
                    "path": img_path
                }
            )
    doc.close()
    return cropped_images


def embed_images_as_base64(markdown_content: str, temp_dir: Path) -> str:
    def _replace_match(match):
        img_desc = match.group(1)
        img_name = match.group(2)
        img_path = temp_dir / img_name
        if img_path.exists():
            with open(img_path, "rb") as f:
                b64_data = base64.b64encode(f.read()).decode("utf-8")
                print(f"🎉 成功将 {img_name} 转为 Base64 内嵌！")
            return f"![{img_desc}](data:image/png;base64,{b64_data})"
        return match.group(0) #如果这张图片文件不存在，就返回原始匹配到的内容

    pattern = r"!\[(.*?)\]\((.*?)\)"
    return re.sub(pattern, _replace_match, markdown_content) 
    #re.sub(pattern, repl, string, count=0, flags=0)；
    #  pattern:要匹配的正则模式; repl:替换内容（可以是字符串或函数); string:要处理的原始文本


def search_papers(title: str, frowang_api_key: str) -> list[dict[str, Any]]:
    query = urlencode({"title": title, "page": 1, "page_size": 100})
    payload = request_json(
        f"{PAPER_LIBRARY_URL}?{query}",
        headers={
            "X-API-Key": frowang_api_key,
            "Accept": "application/json",
        },
    )
    return payload.get("data", {}).get("tasks", [])


def pick_task(tasks: list[dict[str, Any]], title: str) -> PaperTask:
    if not tasks:
        raise RuntimeError(f"没有在论文库中找到：{title}")

    selected = next(
        (task for task in tasks if str(task.get("title", "")).strip() == title.strip()),
        tasks[0],
    )

    return PaperTask(
        title=str(selected.get("title", "")).strip(),
        paper_id=str(selected.get("paper_id", "")).strip(),
        ocr_markdown_url=str(selected.get("ocr_markdown_url", "")).strip(),
        summary_report_url=str(selected.get("summary_report_url", "")).strip(),
        pdf_url=str(selected.get("pdf_url", "")).strip(),
        layout_url=str(selected.get("layout_url", "")).strip(),
        raw=selected,
    )


def fetch_frowang_file(path_or_url: str, frowang_api_key: str) -> str:
    frowang_api_key = require_env("FROWANG_API_KEY")
    url = path_or_url
    if path_or_url.startswith("/"):
        url = urljoin(FROWANG_BASE_URL, path_or_url)
    if url.lower().endswith(".pdf"):
        return request_bytes(url, headers={"X-API-Key": frowang_api_key})

    return request_text(url, headers={"X-API-Key": frowang_api_key})


def deepseek_chat(
    messages: list[dict[str, str]],
    *,
    deepseek_api_key: str,
    model: str = DEFAULT_MODEL,
) -> str:
    payload = request_json(
        DEEPSEEK_CHAT_URL,
        method="POST",
        headers={
            "Authorization": f"Bearer {deepseek_api_key}",
            "Content-Type": "application/json",
        },
        body={
            "model": model,
            "messages": messages,
        },
    )

    try:
        return payload["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"DeepSeek 返回格式异常：{json.dumps(payload, ensure_ascii=False)}") from exc


def classify_paper(summary_report: str, deepseek_api_key: str) -> str:
    result = deepseek_chat(
        [
            {
                "role": "system",
                "content": (
                    "你是一个学术论文分类专家。请阅读用户提供的论文摘要内容和论文标题，"
                    "判断这篇论文属于“实证论文”还是“理论论文”。"
                    "你只需要并且只能回复两个字：“实证”或“理论”，"
                    "不要包含任何标点符号、解释或其他文字。"
                ),
            },
            {"role": "user", "content": summary_report},
        ],
        deepseek_api_key=deepseek_api_key,
    )

    if "实证" in result:
        return "实证"
    if "理论" in result:
        return "理论"
    raise RuntimeError(f"无法识别论文分类结果：{result}")


def get_prompt(prompt_name: str, **kwargs) -> str:
    current_dir = os.path.dirname(os.path.abspath(__file__))
    file_path = os.path.join(current_dir, "prompts", f"{prompt_name}.md")
    
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"找不到prompt: {file_path}")
        
    with open(file_path, "r", encoding="utf-8") as f:
        template_content = f.read().strip()
        
    try:
        return template_content.format(**kwargs)
    except KeyError as e:
        raise ValueError(f"Missing required variable in {prompt_name}.md: {e}")



def generate_report(
    kind: str,
    summary_report: str,
    ocr_markdown_url: str,
    task: PaperTask,
    deepseek_api_key: str,
) -> str:
    if kind == "实证":
        prompt = get_prompt('Empirical',advertisement = ADVERTISEMENT)
    elif kind == "理论":
        prompt = get_prompt('Theoretical',advertisement = ADVERTISEMENT)
    else:
        raise ValueError(f"未知论文类型：{kind}")

    return deepseek_chat(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": summary_report},
        ],
        deepseek_api_key=deepseek_api_key,
    )


def filename_from_markdown(markdown: str, fallback_title: str) -> str:
    match = re.search(r"^#\s*(.+)", markdown)
    title = match.group(1).strip() if match else fallback_title
    title = re.sub(r'[\\/:*?"<>|\n\r\t]+', "_", title).strip(" .")
    return f"{title or '论文摘要'}.md"


def save_report(markdown: str, filename: str, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / filename
    path.write_text(markdown, encoding="utf-8")
    return path



#主流程
def run(args: argparse.Namespace) -> Path:

    title = 'Demand Analysis under Latent Choice Constraints'
    frowang_api_key = require_env("FROWANG_API_KEY")
    deepseek_api_key = require_env("DEEPSEEK_API_KEY")
    tasks = search_papers(title, frowang_api_key)
    task = pick_task(tasks, title)
    print(f"已匹配论文：{task.title}")

    if task.ocr_markdown_url:
        print("正在检查 OCR markdown")
        ocr_markdown_url = fetch_frowang_file(task.ocr_markdown_url, frowang_api_key)
    print("正在下载摘要报告")
    
    summary_report = fetch_frowang_file(task.summary_report_url, frowang_api_key)
    pdf_bytes = (
        fetch_frowang_file(task.pdf_url, frowang_api_key)
        if getattr(task, "pdf_url", None)
        else None
    )
    layout_json = (
        fetch_frowang_file(task.layout_url, frowang_api_key)
        if getattr(task, "layout_url", None)
        else None
    )

    
    with tempfile.TemporaryDirectory() as temp_dir_str:
        temp_dir = Path(temp_dir_str)

        images_data = []
        if pdf_bytes and layout_json:
            images_data = crop_figures_and_tables(
                pdf_bytes, layout_json, temp_dir
            )

        images_list_text = "\n".join( #用 \n（换行符）连接所有生成的字符串(相当于在每个项目之间插入换行)
    [
        f"- `{img['name']}` (第 {img['page']} 页 {img['type']})"
        for img in images_data
    ]
)
        print(images_data)

        user_content = f"""{ocr_markdown_url}

        ---
        【本篇论文可用图表清单如下】：
        {images_list_text}
        """

        def task_a():
            # 第一次调用 DeepSeek：分类。
            print("正在判断论文类型")
            kind = classify_paper(summary_report, deepseek_api_key)
            print(f"论文类型：{kind}")
            # 第二次调用 DeepSeek：生成最终 Markdown。
            print("正在生成 实证/理论 Markdown 报告")
            raw_markdown = generate_report(kind, summary_report, user_content, task, deepseek_api_key)
            final_markdown = embed_images_as_base64(raw_markdown, temp_dir)
            # 提取文件名并保存。
            filename = filename_from_markdown(final_markdown, task.title)
            output_path = save_report(final_markdown, filename, Path(args.output_dir))
            print(f"已保存：{output_path}")
            return output_path

        def task_b():
            print("正在生成 科普 Markdown 报告")
            popular_prompt = get_prompt('popular',advertisement = ADVERTISEMENT)
            raw_markdown = deepseek_chat(
            [
                {"role": "system", "content": popular_prompt},
                {"role": "user", "content": user_content},
            ],
            deepseek_api_key=deepseek_api_key,
        )
            final_markdown = embed_images_as_base64(raw_markdown, temp_dir)
            raw_filename = filename_from_markdown(final_markdown, task.title)
            filename = f"科普_{raw_filename}"
            output_path = save_report(final_markdown, filename, Path(args.output_dir))
            print(f"科普文已保存：{output_path}")
            return output_path

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            print("任务 A 和 任务 B开始同时开始执行")
            future_a = executor.submit(task_a)
            future_b = executor.submit(task_b)
            future_a.result()
            future_b.result()
            print("任务完成")

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="论文摘要 Make 工作流的 Python 注释版")
    parser.add_argument("title", nargs="?", help="论文标题") 
    parser.add_argument("--payload-json", help="Make webhook payload JSON 文件路径") 
    parser.add_argument("--output-dir", default="outputs", help="Markdown 输出目录") 
    parser.add_argument("--email", action="store_true", help="生成后通过 SMTP 发送邮件") 
    return parser.parse_args()

def main() -> int:
    try:
        args = parse_args()
        run(parse_args())
        return 0
    except Exception as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())