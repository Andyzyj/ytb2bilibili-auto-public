"""Y2A-Auto 标签合并。2026-12-20 仅保留本机稿件所需的顺序和去重逻辑。"""
# SPDX-License-Identifier: GPL-3.0-only


def merge_tags(preset: list[str], extra: list[str], *, limit: int) -> list[str]:
    """优先保留人工标签，再用模型生成的标签补足。"""
    seen = set()
    result = []
    for tag in preset + extra:
        tag = tag.strip()
        key = tag.casefold()
        if tag and key not in seen:
            result.append(tag)
            seen.add(key)
            if len(result) == limit:
                break
    return result
