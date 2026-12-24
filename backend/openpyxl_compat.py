"""openpyxl 读取容错补丁。

openpyxl 3.1.x 解析工作表里的 <autoFilter><customFilters><customFilter val="..."> 时，
只允许「数字」或「带首/尾通配符 * 的字符串」。如果导出文件里存了普通中文、日期等
筛选条件（在 Excel/WPS 里筛选过再保存、或某些税局导出模板会带上），openpyxl 会抛
    ValueError: Value must be either numerical or a string containing a wildcard
导致整个工作簿读不出来——用户看到的就是「导入未完成」加上这句英文。

AutoFilter 只影响打开文件时的筛选展示，对取数没有任何作用。这里把负责校验的
描述符改成容错：数字照常转 float，带 * 的字符串照常保留，其余看不懂的筛选值直接
置空，不再阻断工作簿读取。
"""
from __future__ import annotations

_patched = False


def patch_openpyxl_filter_tolerance() -> None:
    """给 openpyxl 的 customFilter 值校验打补丁（幂等，可重复调用）。"""
    global _patched
    if _patched:
        return
    try:
        from openpyxl.worksheet.filters import CustomFilterValueDescriptor
    except Exception:  # pragma: no cover - openpyxl 缺失/结构变化时保持原样
        return

    def _tolerant_set(self, instance, value):
        try:
            if isinstance(value, str):
                if self.pattern.match(value):
                    if "*" in value:
                        self.expected_type = str
                else:
                    value = None
            if value is not None and not isinstance(value, self.expected_type):
                try:
                    value = self.expected_type(value)
                except (TypeError, ValueError):
                    value = None
        except Exception:
            value = None
        instance.__dict__[self.name] = value

    CustomFilterValueDescriptor.__set__ = _tolerant_set
    _patched = True