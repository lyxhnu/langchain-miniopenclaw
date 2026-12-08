"""Agent 上下文层。校验姿态页发送时的日期范围，供本轮工具继承。"""

from datetime import date
from typing import Literal

from pydantic import BaseModel, model_validator


class PostureRange(BaseModel):
    """趋势工具使用的完整起止日期，两个日期均包含当天。"""

    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def validate_range(self):
        """保证起止日期成对且顺序正确，允许默认范围和同日查询。"""
        start, end = self.start_date, self.end_date
        if (start is None) != (end is None) or (start is not None and start > end):
            raise ValueError("开始和结束日期须同时填写，开始日期不能晚于结束日期")
        return self


class PosturePageContext(PostureRange):
    """前端选中的日期范围。空日期代表跟随 Java 的默认观测窗口。"""

    kind: Literal["posture"]
