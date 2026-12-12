"""列表和导出接口共用的日期筛选。"""
from datetime import date, datetime, time, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import InstrumentedAttribute, Query


def filter_created_at(
    query: Query, column: InstrumentedAttribute[datetime], date_from: date | None, date_to: date | None,
) -> Query:
    """首尾日期都包含在内。最大日期没有下一天，省略上界即可。"""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
    if date_from:
        query = query.filter(column >= datetime.combine(date_from, time.min))
    if date_to and date_to < date.max:
        query = query.filter(column < datetime.combine(date_to + timedelta(days=1), time.min))
    return query
