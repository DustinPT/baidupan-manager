"""列表分页工具。

为 Web 控制台的各列表页提供统一的数据库级分页能力：按页读取指定数量的
记录（而不是一次性加载全部），同时返回总数、页码等元信息供模板渲染分页控件。
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session as OrmSession

# 单页默认记录数
DEFAULT_PAGE_SIZE = 20


@dataclass(slots=True)
class Page:
    """分页元信息。

    :param page: 当前页码（从 1 开始）。
    :param page_size: 每页记录数。
    :param total: 满足条件的记录总数。
    """

    page: int
    page_size: int
    total: int

    @property
    def pages(self) -> int:
        """总页数（至少为 1，便于统一渲染）。"""
        if self.total <= 0:
            return 1
        return ceil(self.total / self.page_size)

    @property
    def has_prev(self) -> bool:
        """是否存在上一页。"""
        return self.page > 1

    @property
    def has_next(self) -> bool:
        """是否存在下一页。"""
        return self.page < self.pages

    @property
    def start(self) -> int:
        """当前页第一条记录的序号（从 1 开始，空结果返回 0）。"""
        if self.total <= 0:
            return 0
        return (self.page - 1) * self.page_size + 1

    @property
    def end(self) -> int:
        """当前页最后一条记录的序号。"""
        return min(self.total, self.page * self.page_size)

    def window(self, span: int = 2) -> list[int | None]:
        """返回分页控件的页码序列，``None`` 表示省略号。

        始终包含首页与末页，并保留当前页前后各 ``span`` 页。
        """
        last = self.pages
        selected = {1, last}
        for value in range(self.page - span, self.page + span + 1):
            if 1 <= value <= last:
                selected.add(value)
        result: list[int | None] = []
        previous = 0
        for value in sorted(selected):
            if previous and value - previous > 1:
                result.append(None)
            result.append(value)
            previous = value
        return result


def parse_page(raw: str | int | None) -> int:
    """解析页码参数，非法或小于 1 的值回退为 1。"""
    if isinstance(raw, int):
        return raw if raw > 0 else 1
    text = (raw or "").strip()
    if not text.isdigit():
        return 1
    value = int(text)
    return value if value > 0 else 1


def paginate(
    db: OrmSession,
    stmt: Select,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list, Page]:
    """对查询语句执行分页，返回 ``(当前页记录, 分页元信息)``。

    :param stmt: 已带排序的查询语句；分页会追加 ``LIMIT`` / ``OFFSET``。
    :param page: 目标页码（从 1 开始）；越界时自动回退到最后一页。
    :param page_size: 每页记录数。
    """
    size = max(1, page_size)
    total = int(
        db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    )
    meta = Page(page=max(1, page), page_size=size, total=total)
    # 页码越界（例如筛选条件变化后）时回退到最后一页，避免停留在空白页
    meta.page = min(meta.page, meta.pages)
    rows = list(db.scalars(stmt.limit(size).offset((meta.page - 1) * size)))
    return rows, meta
