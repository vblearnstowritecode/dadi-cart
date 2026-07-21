"""Schema shared by GPT-5.6 and deterministic application code."""

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class ActionType(str, Enum):
    ADD = "add"
    REMOVE = "remove"
    REPLACE = "replace"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    REPEAT_LAST = "repeat_last"
    CLARIFY = "clarify"


class CartAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ActionType
    product_id: str | None = None
    replacement_product_id: str | None = None
    quantity: int | None = None
    confirmation_amount_paise: int | None = None
    reason: str | None = None


class ParseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actions: list[CartAction] = Field(min_length=1, max_length=5)
    needs_clarification: bool
    clarification_question_hi: str | None = None
