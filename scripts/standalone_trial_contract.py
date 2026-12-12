"""ModelGateway's standalone trial using synthetic catalog fixtures."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

PROMPT = """你负责为美国 Amazon 上的商品规划七张互补的商品图。根据请求中的商品事实和参考图片制定策划。
遵循以下要求：

1. 第一张为纯白背景的商品主图。画面清楚显示完整商品，保留真实比例、颜色、杯盖、外形和现有包装文字。
2. 余下六张分别呈现细节、使用方式、日常场景、包装、维护及买家常见疑问。每张选择不同的拍摄视角或
   信息重点。缺少数据时用可见外观说明，严禁虚构尺寸、容量、材质、认证、功效、配件和评价。
3. 每张在 picture_requirement 中用中文明确交代主体、构图、视角、背景、光线和画面比例，
   并说明如何保持商品一致。copywriting_requirements 以中文描述文案规则，若允许画面文案，只写
   简短、自然的美式英语。主图禁止叠加营销文字。
4. 图片规划用于交给另一位执行者。只返回可独立使用的操作指令，不解释推理过程、不输出 Markdown。
"""
Nonblank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class TrialFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    product_name: Nonblank
    category: Nonblank
    sku_count: Annotated[int, Field(strict=True, ge=1)]
    colors: list[Nonblank]
    labels_text: list[Nonblank]


class TrialImage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    route_symbol: Literal["#@"]
    image_type: Nonblank
    picture_requirement: Nonblank
    copywriting_requirements: Nonblank


class TrialPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    images: list[TrialImage]


def render_prompt_variables(source: str, context: dict) -> str:
    return source.replace("{{aspect_ratio}}", context["aspect_ratio"])


def append_runtime_contract(prompt: str, count: int) -> str:
    return prompt + (
        f"\n根对象仅含 schema_version（固定为 1.0）及 images（恰好 {count} 项）。"
        "每个 images 项仅含 route_symbol（固定为 #@）、image_type、"
        "picture_requirement、copywriting_requirements，字段均为非空字符串。"
    )


def parse_product_facts(text: str) -> TrialFacts:
    return TrialFacts.model_validate_json(text)


def parse_meta_prompt_plan(text: str, count: int) -> TrialPlan:
    plan = TrialPlan.model_validate_json(text)
    if len(plan.images) != count:
        raise ValueError("Unexpected number of trial images")
    return plan


def validate_meta_prompt_semantics(plan: TrialPlan, context: dict) -> list[str]:
    errors = []
    for index, item in enumerate(plan.images, start=1):
        picture = item.picture_requirement
        if context["aspect_ratio"] not in picture or "保持" not in picture or not any(
            word in picture for word in ("产品", "商品")
        ):
            errors.append(f"Image {index} lacks aspect ratio or product consistency instructions")
    if len({item.image_type.casefold() for item in plan.images}) != len(plan.images):
        errors.append("Duplicate image roles")
    if not any(word in plan.images[0].picture_requirement for word in ("纯白", "白底", "白色背景")):
        errors.append("The main image lacks a white background")
    return errors
