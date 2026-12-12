from datetime import datetime
from pydantic import BaseModel, ConfigDict, EmailStr, Field


class ContactGroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=255)


class ContactGroupRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None
    created_at: datetime
    member_count: int = 0


class ContactCreate(BaseModel):
    name: str = Field(default="", max_length=120)
    email: EmailStr
    consent_status: bool = True
    group_ids: list[int] = Field(default_factory=list)


class ContactUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    consent_status: bool | None = None
    group_ids: list[int] | None = None


class ContactRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    email: EmailStr
    consent_status: bool
    created_at: datetime
    group_ids: list[int] = Field(default_factory=list)


class InvalidImportRecord(BaseModel):
    row: int
    name: str | None = None
    email: str | None = None
    reason: str


class ContactImportResponse(BaseModel):
    total_rows: int
    imported_count: int
    duplicate_count: int
    invalid_count: int
    invalid_records: list[InvalidImportRecord]
    contacts: list[ContactRead]


class ContactCleanupResponse(BaseModel):
    scanned_count: int
    removed_duplicates: int
    removed_fake_or_invalid: int
    remaining_count: int
    removed_records: list[InvalidImportRecord]


class CheckedEmailEntry(BaseModel):
    row: int
    name: str = ""
    email: EmailStr
    already_saved: bool = False


class SheetCheckResponse(BaseModel):
    total_rows: int
    original_count: int
    duplicate_count: int
    fake_count: int
    original_emails: list[CheckedEmailEntry]
    duplicate_records: list[InvalidImportRecord]
    fake_records: list[InvalidImportRecord]


class SaveCleanContactItem(BaseModel):
    name: str = ""
    email: EmailStr


class SaveCleanContactsRequest(BaseModel):
    group_id: int | None = None
    group_name: str | None = Field(default=None, max_length=120)
    consent_status: bool = True
    contacts: list[SaveCleanContactItem] = Field(min_length=1)


class SaveCleanContactsResponse(BaseModel):
    group_id: int | None = None
    group_name: str | None = None
    created_count: int
    linked_existing_count: int
    total_saved: int


class ExportCustomRequest(BaseModel):
    contacts: list[SaveCleanContactItem] = Field(default_factory=list)


class GroupMemberAssignment(BaseModel):
    contact_ids: list[int] = Field(min_length=1)
