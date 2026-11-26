from pydantic import BaseModel, Field, field_validator


class ReviewInput(BaseModel):
    note: str = Field(min_length=3, max_length=500)
    tree_ids: list[int] | None = Field(default=None, max_length=2000)

    @field_validator("note")
    @classmethod
    def check_note(cls, note):
        if len(note.strip()) < 3:
            raise ValueError("复核意见至少需要三个字符")
        return note.strip()

    @field_validator("tree_ids")
    @classmethod
    def check_tree_ids(cls, tree_ids):
        if tree_ids is not None:
            if not tree_ids:
                raise ValueError("至少选择一条副侧记录补录")
            if any(not isinstance(tree, int) or not 1 <= tree <= 10_000_000 for tree in tree_ids):
                raise ValueError("树木编号须为 1 至 10000000 的整数")
        return tree_ids


class ReviewEntry(ReviewInput):
    run_id: int
    actor: str
    created_at: int
