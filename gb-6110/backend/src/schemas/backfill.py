from pydantic import BaseModel, Field


class LineAmend(BaseModel):
    street: str | None = Field(default=None, min_length=1, max_length=32)
    status: str | None = None
    revision: int | None = Field(default=None, ge=1, le=1_000_000)


class RevokeInput(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class LineView(BaseModel):
    tree: int
    street: str
    status: str
    revision: int
    verified: bool
    dirty: bool
    updated_at: int | None


class SheetView(BaseModel):
    id: int
    run_id: int
    area: str
    state: str
    state_label: str
    suspended: bool
    receipt_no: str | None
    created_by: str
    created_at: int
    posted_at: int | None
    revoked_at: int | None
    revoke_reason: str | None
    lines: list[LineView]


class PostingView(BaseModel):
    sheet_id: int
    state: str
    label: str
    suspended: bool
    receipt_no: str | None
    posted_trees: list[int]
