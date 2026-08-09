import re


MAX_EVIDENCE_FILENAME_BYTES = 240


def safe_filename(name: str, max_length: int = 80) -> str:
    """
    将字符串转换为适合用作文件名的格式。
    """
    cleaned_name = re.sub(r'[\\/:*?"<>|]', "_", name)
    return cleaned_name[:max_length]


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断，避免 macOS 文件名超过单项长度限制。"""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value

    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _safe_filename_component(value: str, fallback: str) -> str:
    component = safe_filename(str(value or "").strip(), max_length=160)
    component = component.strip(" ._")
    return component or fallback


def company_screenshot_filename(
    index: int,
    company_name: str,
    site_name: str,
    *,
    detail: str = "",
    extension: str = ".png",
) -> str:
    """
    生成统一的企业截图文件名。

    主截图固定为 ``编号_企业名_网站.png``；同一企业、同一网站需要保存
    多张截图时，可通过 ``detail`` 在统一主干后追加证据类型或页码。
    """
    try:
        normalized_index = int(index)
    except (TypeError, ValueError) as exc:
        raise ValueError("截图编号必须是正整数。") from exc

    if normalized_index < 1:
        raise ValueError("截图编号必须是正整数。")

    suffix = str(extension or ".png").strip()
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    suffix = re.sub(r"[^A-Za-z0-9.]", "", suffix)
    if not suffix or suffix == ".":
        suffix = ".png"

    company = _safe_filename_component(company_name, "未命名企业")
    site = _truncate_utf8(
        _safe_filename_component(site_name, "未知网站"),
        72,
    )
    detail_component = ""
    if str(detail or "").strip():
        detail_component = _truncate_utf8(
            _safe_filename_component(detail, "证据"),
            72,
        )

    number = f"{normalized_index:03d}"
    trailing_parts = [site]
    if detail_component:
        trailing_parts.append(detail_component)

    fixed_text = f"{number}__{'_'.join(trailing_parts)}{suffix}"
    company_budget = max(
        24,
        MAX_EVIDENCE_FILENAME_BYTES - len(fixed_text.encode("utf-8")),
    )
    company = _truncate_utf8(company, company_budget)

    parts = [number, company, site]
    if detail_component:
        parts.append(detail_component)
    filename = "_".join(parts) + suffix

    if len(filename.encode("utf-8")) > MAX_EVIDENCE_FILENAME_BYTES:
        # 组件上限已经为网站与证据类型预留空间；此分支仅防御极端扩展名。
        stem_budget = MAX_EVIDENCE_FILENAME_BYTES - len(suffix.encode("utf-8"))
        filename = _truncate_utf8("_".join(parts), stem_budget) + suffix

    return filename


def parse_keywords(keywords_text: str) -> list[str]:
    """
    将逗号、中文逗号或换行分隔的文本转换为关键词列表。
    """
    return [
        item.strip()
        for item in re.split(r"[，,\n]", keywords_text)
        if item.strip()
    ]
