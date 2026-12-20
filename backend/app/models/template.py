"""PaperGuard 模板数据模型。

模板 = 章节结构树 + 样式规范 + 封面元信息字段。
学生写作项目基于模板实例化, 格式由模板约束。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.writing_specification import WritingSpecification


class SectionType(str, Enum):
    """章节类型。"""
    COVER = "cover"                 # 封面
    ABSTRACT = "abstract"           # 中文摘要
    ENGLISH_ABSTRACT = "english_abstract"  # 英文摘要
    KEYWORDS = "keywords"            # 中文关键词
    ENGLISH_KEYWORDS = "english_keywords"  # 英文关键词
    TOC = "toc"                     # 目录(自动生成)
    HEADING1 = "heading1"           # 一级标题(章)
    HEADING2 = "heading2"           # 二级标题(节)
    HEADING3 = "heading3"           # 三级标题(小节)
    BODY = "body"                   # 正文容器(内含段落)
    REFERENCES = "references"       # 参考文献
    ACKNOWLEDGEMENT = "acknowledgement"  # 致谢
    APPENDIX = "appendix"           # 附录
    DECLARATION = "declaration"     # 原创承诺书 / 声明 / 授权书


class Align(str, Enum):
    LEFT = "left"
    CENTER = "center"
    RIGHT = "right"
    JUSTIFY = "justify"


class TextStyle(BaseModel):
    """一类元素的排版样式。写作时由模板锁定, 学生不可修改。"""
    model_config = ConfigDict(extra="allow")

    font_zh: str = "宋体"
    font_en: str = "Times New Roman"
    size_pt: float = 12.0
    bold: bool = False
    italic: bool = False
    underline: bool = False
    align: Align = Align.JUSTIFY
    line_spacing: float = 1.5
    line_spacing_rule: str = "auto"        # auto=倍数(exact/atLeast 时 line_spacing 为磅值)
    space_before_pt: float = 0.0
    space_after_pt: float = 0.0
    first_line_indent_chars: float = 0.0   # 首行缩进(字符)
    hanging_indent_cm: float = 0.0         # 悬挂缩进(厘米)
    color: str = ""                        # RRGGBB, 空=不指定(继承模板样式)
    highlight: str | None = None
    vert_align: str | None = None
    page_break_before: bool = False        # 该元素前分页


class TemplateSection(BaseModel):
    """章节树节点。"""
    key: str = Field(min_length=1)
    type: SectionType
    title: str
    required: bool = True
    style: TextStyle | None = None          # 覆盖该类元素的默认样式
    children: list["TemplateSection"] = []


class MetaField(BaseModel):
    """封面元信息字段(题目/作者/学号/专业/导师/日期等)。"""
    key: str
    label: str
    required: bool = True


class CoverField(BaseModel):
    """封面上的一个信息项: 标签 + 取值来源。"""
    label: str = ""                    # 标签文本(含全角冒号, 如 "题目：")
    key: str = ""                      # 元信息 key; 空表示静态文本
    value: str = ""                    # key 为空时使用的静态值
    label_style: TextStyle | None = None
    value_style: TextStyle | None = None


class CoverBlock(BaseModel):
    """封面版式元素, 按顺序渲染(标题行/字段行/信息表/空行)。"""
    kind: str = "text"                 # text | field | table | spacer
    text: str = ""                     # kind=text 的静态文本
    style: TextStyle | None = None     # kind=text / spacer 的段落样式
    fields: list[CoverField] = []      # kind=field(1 项) / kind=table(多行)
    column_widths_cm: list[float] = [] # kind=table 的列宽


class PaperTemplate(BaseModel):
    """论文模板: 结构 + 样式 + 封面字段。"""
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    description: str = ""
    created_at: str = ""
    updated_at: str = ""
    sections: list[TemplateSection] = []
    styles: dict[str, TextStyle] = {}       # SectionType.value -> 默认样式
    page_layout: dict[str, float] = {}      # 页面尺寸/页边距/页眉页脚距离(cm)
    meta_fields: list[MetaField] = []
    cover_blocks: list[CoverBlock] = []     # 封面版式(为空时按 meta_fields 逐行渲染)
    source_docx: str = ""                   # 导入时的模板 docx 文件名(导出以此为基底)
    allow_structure_edit: bool = True       # 允许学生在写作中调整/增删章节框架
    version: str = "1"                      # 模板内容版本, 项目快照引用此版本
    rule_packs: list[str] = []              # 内置格式规则包, 与写作规范独立
    requirement_set_ids: list[str] = []     # 可绑定的学校/教师规范集合
    organization_context: dict[str, str] = {}  # 模板适用的默认组织作用域
    writing_specification: WritingSpecification | None = None  # 源 Word 的待确认规范与证据
    source_execution: dict = Field(default_factory=dict)  # 服务端确认并签名的母版执行配置
    admission_provenance: dict[str, Any] = Field(default_factory=dict)  # 发布候选、源文件与试排证据绑定


# ---------------------------------------------------------------------------
# 内置默认样式(GB/T 7713 学位论文常见规范), 新模板的起点
# ---------------------------------------------------------------------------

DEFAULT_STYLES: dict[str, TextStyle] = {
    "cover_title": TextStyle(font_zh="黑体", size_pt=22.0, bold=True, align=Align.CENTER,
                             space_before_pt=24.0, space_after_pt=24.0),
    "cover_meta": TextStyle(font_zh="宋体", size_pt=16.0, align=Align.CENTER,
                            line_spacing=2.0),
    "abstract": TextStyle(font_zh="黑体", size_pt=18.0, bold=True, align=Align.CENTER,
                          space_before_pt=24.0, space_after_pt=18.0,
                          page_break_before=True),
    "english_abstract": TextStyle(font_zh="Times New Roman", font_en="Times New Roman", size_pt=18.0,
                                   align=Align.CENTER, line_spacing=1.0),
    "keywords": TextStyle(font_zh="宋体", font_en="Times New Roman", size_pt=10.5,
                          align=Align.JUSTIFY, line_spacing=1.5),
    "english_keywords": TextStyle(font_zh="Times New Roman", font_en="Times New Roman", size_pt=10.5,
                                  align=Align.LEFT, line_spacing=1.5),
    "toc": TextStyle(font_zh="黑体", size_pt=18.0, bold=True, align=Align.CENTER,
                     space_before_pt=24.0, space_after_pt=18.0, page_break_before=True),
    "heading1": TextStyle(font_zh="黑体", size_pt=18.0, bold=True, align=Align.CENTER,
                          space_before_pt=24.0, space_after_pt=18.0,
                          page_break_before=True),
    "heading2": TextStyle(font_zh="黑体", size_pt=15.0, bold=True, align=Align.LEFT,
                          space_before_pt=18.0, space_after_pt=12.0),
    "heading3": TextStyle(font_zh="黑体", size_pt=14.0, bold=True, align=Align.LEFT,
                          space_before_pt=12.0, space_after_pt=6.0),
    "body": TextStyle(font_zh="宋体", size_pt=12.0, align=Align.JUSTIFY,
                      line_spacing=1.5, first_line_indent_chars=2.0),
    "references": TextStyle(font_zh="宋体", size_pt=12.0, align=Align.JUSTIFY,
                            line_spacing=1.5, page_break_before=True),
    "acknowledgement": TextStyle(font_zh="宋体", size_pt=12.0, align=Align.JUSTIFY,
                                 line_spacing=1.5, first_line_indent_chars=2.0,
                                 page_break_before=True),
    "appendix": TextStyle(font_zh="宋体", size_pt=12.0, align=Align.JUSTIFY,
                          line_spacing=1.5, first_line_indent_chars=2.0,
                          page_break_before=True),
    "declaration": TextStyle(font_zh="宋体", size_pt=12.0, align=Align.JUSTIFY,
                             line_spacing=1.5, first_line_indent_chars=2.0,
                             page_break_before=True),
    # 图表规范
    "figure_caption": TextStyle(font_zh="宋体", size_pt=10.5, align=Align.CENTER,
                                space_before_pt=6.0, space_after_pt=12.0),
    "table_caption": TextStyle(font_zh="宋体", size_pt=10.5, align=Align.CENTER,
                               space_before_pt=12.0, space_after_pt=6.0),
    "table_cell": TextStyle(font_zh="宋体", size_pt=10.5, align=Align.CENTER),
    "code": TextStyle(font_zh="宋体", font_en="Times New Roman", size_pt=10.5,
                      line_spacing=1.25),
}
