"""Regression tests for knowledge base chunkers."""

import pytest

from astrbot.core.knowledge_base.chunking.fixed_size import FixedSizeChunker
from astrbot.core.knowledge_base.chunking.markdown import MarkdownChunker
from astrbot.core.knowledge_base.chunking.recursive import RecursiveCharacterChunker


@pytest.mark.asyncio
async def test_fixed_size_chunker_stops_after_covering_the_input() -> None:
    chunker = FixedSizeChunker(chunk_size=5, chunk_overlap=3)

    assert await chunker.chunk("abcde") == ["abcde"]
    assert await chunker.chunk("abcdefgh") == ["abcde", "cdefg", "efgh"]


@pytest.mark.asyncio
@pytest.mark.parametrize("heading", ["# Weapons\n\n", ""])
async def test_markdown_chunker_splits_tables_between_rows(heading: str) -> None:
    header = "| Name | Type | Material |\n| --- | :-: | --- |\n"
    rows = [f"| Weapon {i} | Sword | Material number {i} |" for i in range(12)]
    text = f"{heading}Intro.\n\n{header}" + "\n".join(rows) + "\n\nClosing note."

    chunks = await MarkdownChunker(chunk_size=150, chunk_overlap=20).chunk(text)

    assert len(chunks) > 1
    assert all(len(chunk) <= 150 for chunk in chunks)
    assert all(header in chunk for chunk in chunks if "Weapon " in chunk)
    # Every row appears once and whole; overlap must not leave row fragments.
    lines = [line for chunk in chunks for line in chunk.split("\n")]
    assert [line for line in lines if "Weapon " in line] == rows
    assert "Intro." in chunks[0]
    assert "Closing note." in chunks[-1]


@pytest.mark.asyncio
async def test_markdown_chunker_keeps_row_label_when_a_cell_is_too_long() -> None:
    words = [f"word{i}" for i in range(60)]
    padding = "-" * len(" ".join(words))
    text = (
        f"# T\n\n| Name | Description |\n| --- | {padding} |\n"
        f"| a \\| b | {' '.join(words)} |\n"
    )

    chunks = await MarkdownChunker(chunk_size=120, chunk_overlap=20).chunk(text)

    parts = [chunk for chunk in chunks if "word" in chunk]
    assert len(parts) > 1
    assert all(len(chunk) <= 120 for chunk in chunks)
    prefix = "| Name | Description |\n| --- | --- |\n| a \\| b | "
    assert all(prefix in part and part.endswith(" |") for part in parts)
    found = [word for part in parts for word in part.split() if "word" in word]
    assert found == words


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "block",
    [
        # A table inside a fence is code.
        "```\n| a | b |\n| --- | --- |\n" + "| 1 | 2 |\n" * 20 + "```",
        # Repeating a header this wide would leave no room for the rows.
        f"| {'h' * 70} | b |\n| --- | --- |\n" + "| 1 | 2 |\n" * 20,
        # There are no rows to put under the header.
        f"{'intro ' * 15}\n| {'h' * 40} | b |\n| --- | --- |\n",
    ],
    ids=["fenced", "wide-header", "header-only"],
)
async def test_markdown_chunker_does_not_repeat_unsuitable_headers(block: str) -> None:
    chunks = await MarkdownChunker(chunk_size=100, chunk_overlap=0).chunk(block)

    assert len(chunks) > 1
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert "".join("".join(chunks).split()) == "".join(block.split())


@pytest.mark.asyncio
async def test_markdown_chunker_heading_merge_depth_and_overlap():
    # Nested heading-only sections do not duplicate ancestors (#11798)
    assert await MarkdownChunker(chunk_size=1024).chunk(
        "# 配装推荐\n\n## 武器\n\n### 主武器\n\n正文\n"
    ) == ["# 配装推荐\n\n## 武器\n\n### 主武器\n正文"]
    assert await MarkdownChunker(chunk_size=1024).chunk(
        "# A\n\nintro\n\n## A\n\n### C\n\ntext\n"
    ) == ["# A\nintro", "A\n\n## A\n\n### C\ntext"]

    # Headings deeper than max_heading_depth stay in parent body (#10938)
    assert await MarkdownChunker(chunk_size=1024, max_heading_depth=2).chunk(
        "# Top\n\n## Sub\n\n### Deep\n\ndetails\n"
    ) == ["# Top\n\n## Sub\n### Deep\n\ndetails"]

    # Long ancestor heading scales overlap instead of raising ValueError (#9998)
    chunks = await MarkdownChunker(chunk_size=256, chunk_overlap=100).chunk(
        f"# {'A' * 200}\n\n## Child\n" + "B" * 600
    )
    assert chunks


@pytest.mark.asyncio
async def test_markdown_chunker_keeps_fence_with_info_string_inside_code() -> None:
    example = "# Example\n```markdown\n```python\n# code comment\nprint(1)\n```"
    following = "# Next section\nMore text"

    chunks = await MarkdownChunker().chunk(f"{example}\n\n{following}")

    assert chunks == [example, following]


@pytest.mark.asyncio
async def test_recursive_chunker_overlap_stays_within_chunk_size():
    text = "\n\n".join(f"p{i}-" + "a" * 35 for i in range(6))
    chunks = await RecursiveCharacterChunker(chunk_size=50, chunk_overlap=20).chunk(
        text
    )

    assert len(chunks) > 1
    assert all(len(c) <= 50 for c in chunks)
