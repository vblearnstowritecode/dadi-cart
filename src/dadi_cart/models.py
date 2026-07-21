"""Schema shared by GPT-5.6 and deterministic application code."""

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class ActionType(str, Enum):
    ADD = "add"
    DISCOVER = "discover"
    REMOVE = "remove"
    REPLACE = "replace"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    REPEAT_LAST = "repeat_last"
    QUERY_LIST = "query_list"
    CLARIFY = "clarify"


class ListQueryType(str, Enum):
    COUNT = "count"
    CONTENTS = "contents"
    SUMMARY = "summary"
    ITEM_PRESENCE = "item_presence"
    ITEM_QUANTITY = "item_quantity"


class CartAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ActionType
    product_id: str | None = None
    replacement_product_id: str | None = None
    quantity: int | None = None
    confirmation_amount_paise: int | None = None
    search_query: str | None = Field(default=None, min_length=1, max_length=120)
    alternate_search_queries: list[str] = Field(default_factory=list, max_length=2)
    list_query_type: ListQueryType | None = None
    list_query_text: str | None = Field(default=None, min_length=1, max_length=100)
    reason: str | None = None


class ParseResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actions: list[CartAction] = Field(min_length=1, max_length=5)
    needs_clarification: bool
    clarification_question_hi: str | None = None
