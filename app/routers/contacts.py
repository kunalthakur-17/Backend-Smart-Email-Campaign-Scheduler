import csv
import io

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import get_settings
from app.core.security import get_current_user
from app.database import get_db
from app.models.contact import Contact, ContactGroup, UnsubscribeEntry
from app.models.user import User
from app.schemas.contact import (
    CheckedEmailEntry,
    ContactCleanupResponse,
    ContactCreate,
    ContactGroupCreate,
    ContactGroupRead,
    ContactImportResponse,
    ContactRead,
    ContactUpdate,
    ExportCustomRequest,
    GroupMemberAssignment,
    InvalidImportRecord,
    SaveCleanContactsRequest,
    SaveCleanContactsResponse,
    SheetCheckResponse,
)
from app.services.email_validation import prewarm_domain_cache, validate_contact_email

router = APIRouter(prefix="/contacts", tags=["Contacts & Groups"])


def _to_contact_read(contact: Contact) -> ContactRead:
    return ContactRead(
        id=contact.id,
        name=contact.name,
        email=contact.email,
        consent_status=contact.consent_status,
        created_at=contact.created_at,
        group_ids=[g.id for g in contact.groups],
    )


def _get_user_groups_by_ids(db: Session, user_id: int, group_ids: list[int]) -> list[ContactGroup]:
    if not group_ids:
        return []
    groups = (
        db.execute(
            select(ContactGroup).where(
                ContactGroup.user_id == user_id,
                ContactGroup.id.in_(group_ids),
            )
        )
        .scalars()
        .all()
    )
    if len(groups) != len(set(group_ids)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more contact groups were not found",
        )
    return list(groups)


@router.get("/groups", response_model=list[ContactGroupRead])
def list_groups(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ContactGroupRead]:
    groups = (
        db.execute(
            select(ContactGroup)
            .options(selectinload(ContactGroup.contacts))
            .where(ContactGroup.user_id == current_user.id)
            .order_by(ContactGroup.name.asc())
        )
        .scalars()
        .all()
    )
    return [
        ContactGroupRead(
            id=g.id,
            name=g.name,
            description=g.description,
            created_at=g.created_at,
            member_count=len(g.contacts),
        )
        for g in groups
    ]


@router.post("/groups", response_model=ContactGroupRead, status_code=status.HTTP_201_CREATED)
def create_group(
    payload: ContactGroupCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactGroupRead:
    name = payload.name.strip()
    existing = db.execute(
        select(ContactGroup).where(
            ContactGroup.user_id == current_user.id,
            ContactGroup.name == name,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A contact group with this name already exists",
        )

    group = ContactGroup(
        user_id=current_user.id,
        name=name,
        description=payload.description.strip() if payload.description else None,
    )
    db.add(group)
    db.commit()
    db.refresh(group)
    return ContactGroupRead(
        id=group.id,
        name=group.name,
        description=group.description,
        created_at=group.created_at,
        member_count=0,
    )


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group(
    group_id: int,
    delete_contacts: bool = Query(default=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    group = db.execute(
        select(ContactGroup)
        .options(selectinload(ContactGroup.contacts))
        .where(ContactGroup.id == group_id, ContactGroup.user_id == current_user.id)
    ).scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")

    contact_ids = [c.id for c in group.contacts] if delete_contacts else []
    db.delete(group)
    db.flush()

    if contact_ids:
        contacts_to_delete = (
            db.execute(
                select(Contact).where(
                    Contact.user_id == current_user.id,
                    Contact.id.in_(contact_ids),
                )
            )
            .scalars()
            .all()
        )
        for contact in contacts_to_delete:
            db.delete(contact)

    db.commit()


@router.post("/groups/{group_id}/members", response_model=ContactGroupRead)
def add_members_to_group(
    group_id: int,
    payload: GroupMemberAssignment,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactGroupRead:
    group = db.execute(
        select(ContactGroup)
        .options(selectinload(ContactGroup.contacts))
        .where(ContactGroup.id == group_id, ContactGroup.user_id == current_user.id)
    ).scalar_one_or_none()
    if group is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found")

    contacts = (
        db.execute(
            select(Contact).where(
                Contact.user_id == current_user.id,
                Contact.id.in_(payload.contact_ids),
            )
        )
        .scalars()
        .all()
    )
    existing_ids = {c.id for c in group.contacts}
    for contact in contacts:
        if contact.id not in existing_ids:
            group.contacts.append(contact)
    db.commit()
    db.refresh(group)
    return ContactGroupRead(
        id=group.id,
        name=group.name,
        description=group.description,
        created_at=group.created_at,
        member_count=len(group.contacts),
    )


@router.get("", response_model=list[ContactRead])
def list_contacts(
    group_id: int | None = Query(default=None),
    search: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[ContactRead]:
    stmt = (
        select(Contact)
        .options(selectinload(Contact.groups))
        .where(Contact.user_id == current_user.id)
        .order_by(Contact.created_at.desc(), Contact.id.desc())
    )
    contacts = db.execute(stmt).scalars().all()
    if group_id is not None:
        contacts = [c for c in contacts if any(g.id == group_id for g in c.groups)]
    if search:
        term = search.strip().lower()
        contacts = [
            c for c in contacts if term in c.name.lower() or term in c.email.lower()
        ]
    return [_to_contact_read(c) for c in contacts]


@router.post("", response_model=ContactRead, status_code=status.HTTP_201_CREATED)
def create_contact(
    payload: ContactCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactRead:
    normalized_email = payload.email.lower().strip()
    existing = db.execute(
        select(Contact).where(
            Contact.user_id == current_user.id,
            Contact.email == normalized_email,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A contact with this email already exists",
        )

    groups = _get_user_groups_by_ids(db, current_user.id, payload.group_ids)
    contact = Contact(
        user_id=current_user.id,
        name=payload.name.strip(),
        email=normalized_email,
        consent_status=payload.consent_status,
        groups=groups,
    )
    db.add(contact)
    db.commit()
    db.refresh(contact)
    return _to_contact_read(contact)


@router.patch("/{contact_id}", response_model=ContactRead)
def update_contact(
    contact_id: int,
    payload: ContactUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactRead:
    contact = db.execute(
        select(Contact)
        .options(selectinload(Contact.groups))
        .where(Contact.id == contact_id, Contact.user_id == current_user.id)
    ).scalar_one_or_none()
    if contact is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found")

    if payload.name is not None:
        contact.name = payload.name.strip()
    if payload.consent_status is not None:
        contact.consent_status = payload.consent_status
        if payload.consent_status:
            # Remove from unsubscribe list if user explicitly restores consent
            unsub = db.execute(
                select(UnsubscribeEntry).where(
                    UnsubscribeEntry.user_id == current_user.id,
                    UnsubscribeEntry.email == contact.email,
                )
            ).scalar_one_or_none()
            if unsub is not None:
                db.delete(unsub)
    if payload.group_ids is not None:
        contact.groups = _get_user_groups_by_ids(db, current_user.id, payload.group_ids)

    db.commit()
    db.refresh(contact)
    return _to_contact_read(contact)


@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_contact(
    contact_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    contact = db.get(Contact, contact_id)
    if contact is None or contact.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found")
    db.delete(contact)
    db.commit()


@router.delete("", status_code=status.HTTP_200_OK)
def delete_all_contacts(
    group_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> dict[str, int]:
    """Delete all contacts for the current user (or all contacts inside a specific group)."""
    contacts = (
        db.execute(
            select(Contact)
            .options(selectinload(Contact.groups))
            .where(Contact.user_id == current_user.id)
        )
        .scalars()
        .all()
    )
    if group_id is not None:
        contacts = [c for c in contacts if any(g.id == group_id for g in c.groups)]

    deleted_count = len(contacts)
    for c in contacts:
        db.delete(c)
    db.commit()
    return {"deleted_count": deleted_count}


_EMAIL_HEADER_ALIASES = {
    "email",
    "email_address",
    "e_mail",
    "mail",
    "email_id",
    "recipient",
    "recipients",
    "to",
    "emails",
}
_NAME_HEADER_ALIASES = {"name", "full_name", "first_name", "recipient_name", "contact_name"}
_CONSENT_HEADER_ALIASES = {"consent", "consent_status", "subscribed"}


def _normalize_header(value: object) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def _looks_like_email_cell(value: str) -> bool:
    stripped = value.strip()
    return "@" in stripped and "." in stripped.split("@")[-1]


def _rows_from_matrix(raw_matrix: list[list[str]]) -> list[dict[str, str]]:
    non_empty = [
        [str(cell or "").strip() for cell in row]
        for row in raw_matrix
        if any(str(cell or "").strip() for cell in row)
    ]
    if not non_empty:
        return []

    first_row = non_empty[0]
    first_row_has_email = any(_looks_like_email_cell(cell) for cell in first_row)

    # Case 1: Headerless file (e.g., email-only list with one email per line)
    if first_row_has_email:
        parsed_headerless: list[dict[str, str]] = []
        for idx, row in enumerate(non_empty, start=1):
            email_val = next((c for c in row if "@" in c), row[0] if row else "")
            name_val = next((c for c in row if c and c != email_val), "")
            parsed_headerless.append(
                {
                    "_row_num": str(idx),
                    "name": name_val,
                    "email": email_val,
                }
            )
        return parsed_headerless

    # Case 2: File with header row
    headers = [_normalize_header(h) for h in first_row]
    email_idx = next((i for i, h in enumerate(headers) if h in _EMAIL_HEADER_ALIASES), None)
    name_idx = next((i for i, h in enumerate(headers) if h in _NAME_HEADER_ALIASES), None)
    consent_idx = next((i for i, h in enumerate(headers) if h in _CONSENT_HEADER_ALIASES), None)

    # Fallback if header wasn't a known alias (e.g. single-column custom header)
    if email_idx is None:
        if len(headers) == 1:
            email_idx = 0
        else:
            for col_i in range(len(headers)):
                if any(
                    col_i < len(r) and _looks_like_email_cell(r[col_i])
                    for r in non_empty[1:5]
                ):
                    email_idx = col_i
                    break

    parsed: list[dict[str, str]] = []
    for idx, row in enumerate(non_empty[1:], start=2):
        email_val = row[email_idx].strip() if email_idx is not None and email_idx < len(row) else ""
        name_val = row[name_idx].strip() if name_idx is not None and name_idx < len(row) else ""
        consent_val = (
            row[consent_idx].strip()
            if consent_idx is not None and consent_idx < len(row)
            else ""
        )
        parsed.append(
            {
                "_row_num": str(idx),
                "name": name_val,
                "email": email_val,
                "consent": consent_val,
            }
        )
    return parsed


def _parse_rows_from_upload(filename: str, content: bytes) -> list[dict[str, str]]:
    lower_name = (filename or "").lower()
    if lower_name.endswith(".xlsx") or lower_name.endswith(".xlsm"):
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        ws = wb.active
        matrix = [
            [str(val).strip() if val is not None else "" for val in row_vals]
            for row_vals in ws.iter_rows(values_only=True)
        ]
        return _rows_from_matrix(matrix)

    # Default to CSV
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")

    delimiter = ","
    sample = text[:2048]
    if ";" in sample and "," not in sample:
        delimiter = ";"

    matrix = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return _rows_from_matrix(matrix)


@router.post("/import", response_model=ContactImportResponse)
async def import_contacts(
    file: UploadFile = File(...),
    group_id: int | None = Form(default=None),
    consent_status: bool = Form(default=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactImportResponse:
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )

    target_group: ContactGroup | None = None
    if group_id is not None:
        target_group = db.get(ContactGroup, group_id)
        if target_group is None or target_group.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected contact group not found",
            )

    rows = _parse_rows_from_upload(file.filename or "contacts.csv", raw_bytes)
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No contacts found in file. Upload a CSV or Excel file with email addresses.",
        )

    existing_emails = {
        email.lower()
        for email in db.execute(
            select(Contact.email).where(Contact.user_id == current_user.id)
        )
        .scalars()
        .all()
    }
    seen_in_file: set[str] = set()
    settings = get_settings()
    domain_cache = prewarm_domain_cache(
        [row.get("email") or "" for row in rows],
        verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
    )
    invalid_records: list[InvalidImportRecord] = []
    created_contacts: list[Contact] = []
    duplicate_count = 0

    for row in rows:
        row_num = int(row.get("_row_num") or 1)
        raw_name = row.get("name") or ""
        raw_email = row.get("email") or ""
        normalized_email, reject_reason = validate_contact_email(
            raw_email,
            verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
            domain_cache=domain_cache,
        )
        if normalized_email is None:
            invalid_records.append(
                InvalidImportRecord(
                    row=row_num,
                    name=raw_name or None,
                    email=raw_email or None,
                    reason=reject_reason or "Invalid or fake email",
                )
            )
            continue

        if normalized_email in existing_emails or normalized_email in seen_in_file:
            duplicate_count += 1
            continue

        seen_in_file.add(normalized_email)
        row_consent = consent_status
        if row.get("consent"):
            row_consent = row["consent"].lower() in {"true", "1", "yes", "y"}

        contact = Contact(
            user_id=current_user.id,
            name=raw_name,
            email=normalized_email,
            consent_status=row_consent,
            groups=[target_group] if target_group is not None else [],
        )
        db.add(contact)
        created_contacts.append(contact)

    db.commit()
    for c in created_contacts:
        db.refresh(c)

    return ContactImportResponse(
        total_rows=len(rows),
        imported_count=len(created_contacts),
        duplicate_count=duplicate_count,
        invalid_count=len(invalid_records),
        invalid_records=invalid_records,
        contacts=[_to_contact_read(c) for c in created_contacts],
    )


@router.post("/cleanup", response_model=ContactCleanupResponse)
def cleanup_contacts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> ContactCleanupResponse:
    """Remove duplicate, fake, disposable, or undeliverable contacts from the user's saved list."""
    settings = get_settings()
    contacts = (
        db.execute(
            select(Contact)
            .where(Contact.user_id == current_user.id)
            .order_by(Contact.id.asc())
        )
        .scalars()
        .all()
    )

    seen_emails: set[str] = set()
    domain_cache = prewarm_domain_cache(
        [c.email for c in contacts],
        verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
    )
    removed_duplicates = 0
    removed_fake_or_invalid = 0
    removed_records: list[InvalidImportRecord] = []

    for idx, contact in enumerate(contacts, start=1):
        normalized_email, reject_reason = validate_contact_email(
            contact.email,
            verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
            domain_cache=domain_cache,
        )
        if normalized_email is None:
            removed_fake_or_invalid += 1
            removed_records.append(
                InvalidImportRecord(
                    row=idx,
                    name=contact.name or None,
                    email=contact.email,
                    reason=reject_reason or "Fake or invalid email",
                )
            )
            db.delete(contact)
            continue

        if normalized_email in seen_emails:
            removed_duplicates += 1
            removed_records.append(
                InvalidImportRecord(
                    row=idx,
                    name=contact.name or None,
                    email=contact.email,
                    reason="Duplicate email",
                )
            )
            db.delete(contact)
            continue

        if contact.email != normalized_email:
            contact.email = normalized_email
        seen_emails.add(normalized_email)

    db.commit()
    return ContactCleanupResponse(
        scanned_count=len(contacts),
        removed_duplicates=removed_duplicates,
        removed_fake_or_invalid=removed_fake_or_invalid,
        remaining_count=len(seen_emails),
        removed_records=removed_records,
    )


@router.get("/export")
def export_clean_contacts(
    group_id: int | None = Query(default=None),
    file_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Download saved clean/deduplicated contacts as a CSV or Excel (.xlsx) file."""
    contacts = (
        db.execute(
            select(Contact)
            .options(selectinload(Contact.groups))
            .where(Contact.user_id == current_user.id)
            .order_by(Contact.id.asc())
        )
        .scalars()
        .all()
    )
    if group_id is not None:
        contacts = [c for c in contacts if any(g.id == group_id for g in c.groups)]

    include_name = any((c.name or "").strip() for c in contacts)

    if file_format == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "Cleaned Emails"
        if include_name:
            ws.append(["name", "email"])
            for c in contacts:
                ws.append([c.name, c.email])
        else:
            ws.append(["email"])
            for c in contacts:
                ws.append([c.email])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": 'attachment; filename="original_cleaned_emails.xlsx"'
            },
        )

    output = io.StringIO()
    writer = csv.writer(output)
    if include_name:
        writer.writerow(["name", "email"])
        for c in contacts:
            writer.writerow([c.name, c.email])
    else:
        writer.writerow(["email"])
        for c in contacts:
            writer.writerow([c.email])

    csv_bytes = output.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="original_cleaned_emails.csv"'
        },
    )


@router.post("/check-sheet", response_model=SheetCheckResponse)
async def check_email_sheet(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SheetCheckResponse:
    """Inspect a CSV/Excel sheet without saving: separate original, duplicate, and fake emails."""
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded file is empty",
        )

    rows = _parse_rows_from_upload(file.filename or "contacts.csv", raw_bytes)
    if not rows:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No contacts found in file. Upload a CSV or Excel file with email addresses.",
        )

    existing_emails = {
        email.lower()
        for email in db.execute(
            select(Contact.email).where(Contact.user_id == current_user.id)
        )
        .scalars()
        .all()
    }
    seen_in_file: set[str] = set()
    settings = get_settings()
    domain_cache = prewarm_domain_cache(
        [row.get("email") or "" for row in rows],
        verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
    )

    original_emails: list[CheckedEmailEntry] = []
    duplicate_records: list[InvalidImportRecord] = []
    fake_records: list[InvalidImportRecord] = []

    for row in rows:
        row_num = int(row.get("_row_num") or 1)
        raw_name = row.get("name") or ""
        raw_email = row.get("email") or ""

        normalized_email, reject_reason = validate_contact_email(
            raw_email,
            verify_mx=settings.VERIFY_EMAIL_MX_ON_IMPORT,
            domain_cache=domain_cache,
        )
        if normalized_email is None:
            fake_records.append(
                InvalidImportRecord(
                    row=row_num,
                    name=raw_name or None,
                    email=raw_email or None,
                    reason=reject_reason or "Fake or invalid email",
                )
            )
            continue

        if normalized_email in seen_in_file:
            duplicate_records.append(
                InvalidImportRecord(
                    row=row_num,
                    name=raw_name or None,
                    email=normalized_email,
                    reason="Duplicate in uploaded sheet",
                )
            )
            continue

        seen_in_file.add(normalized_email)
        original_emails.append(
            CheckedEmailEntry(
                row=row_num,
                name=raw_name,
                email=normalized_email,
                already_saved=normalized_email in existing_emails,
            )
        )

    return SheetCheckResponse(
        total_rows=len(rows),
        original_count=len(original_emails),
        duplicate_count=len(duplicate_records),
        fake_count=len(fake_records),
        original_emails=original_emails,
        duplicate_records=duplicate_records,
        fake_records=fake_records,
    )


@router.post("/save-clean", response_model=SaveCleanContactsResponse)
def save_clean_contacts(
    payload: SaveCleanContactsRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SaveCleanContactsResponse:
    """Save verified original emails and optionally create or assign a contact group."""
    target_group: ContactGroup | None = None
    if payload.group_name and payload.group_name.strip():
        clean_group_name = payload.group_name.strip()
        target_group = db.execute(
            select(ContactGroup).where(
                ContactGroup.user_id == current_user.id,
                ContactGroup.name == clean_group_name,
            )
        ).scalar_one_or_none()
        if target_group is None:
            target_group = ContactGroup(
                user_id=current_user.id,
                name=clean_group_name,
            )
            db.add(target_group)
            db.flush()
    elif payload.group_id is not None:
        target_group = db.get(ContactGroup, payload.group_id)
        if target_group is None or target_group.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Selected contact group not found",
            )

    existing_contacts = {
        c.email.lower(): c
        for c in db.execute(
            select(Contact)
            .options(selectinload(Contact.groups))
            .where(Contact.user_id == current_user.id)
        )
        .scalars()
        .all()
    }

    created_count = 0
    linked_existing_count = 0
    seen_payload: set[str] = set()

    for item in payload.contacts:
        norm_email = item.email.lower().strip()
        if norm_email in seen_payload:
            continue
        seen_payload.add(norm_email)

        existing = existing_contacts.get(norm_email)
        if existing is not None:
            if target_group is not None and all(g.id != target_group.id for g in existing.groups):
                existing.groups.append(target_group)
                linked_existing_count += 1
            continue

        contact = Contact(
            user_id=current_user.id,
            name=item.name.strip(),
            email=norm_email,
            consent_status=payload.consent_status,
            groups=[target_group] if target_group is not None else [],
        )
        db.add(contact)
        existing_contacts[norm_email] = contact
        created_count += 1

    db.commit()
    return SaveCleanContactsResponse(
        group_id=target_group.id if target_group else None,
        group_name=target_group.name if target_group else None,
        created_count=created_count,
        linked_existing_count=linked_existing_count,
        total_saved=created_count + linked_existing_count,
    )


@router.post("/export-custom")
def export_custom_contacts(
    payload: ExportCustomRequest,
    file_format: str = Query(default="csv", alias="format", pattern="^(csv|xlsx)$"),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Download a verified/checked contact list directly as CSV or XLSX."""
    include_name = any((c.name or "").strip() for c in payload.contacts)

    if file_format == "xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "Original Emails"
        if include_name:
            ws.append(["name", "email"])
            for c in payload.contacts:
                ws.append([c.name, str(c.email)])
        else:
            ws.append(["email"])
            for c in payload.contacts:
                ws.append([str(c.email)])

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": 'attachment; filename="original_cleaned_emails.xlsx"'
            },
        )

    output = io.StringIO()
    writer = csv.writer(output)
    if include_name:
        writer.writerow(["name", "email"])
        for c in payload.contacts:
            writer.writerow([c.name, str(c.email)])
    else:
        writer.writerow(["email"])
        for c in payload.contacts:
            writer.writerow([str(c.email)])

    csv_bytes = output.getvalue().encode("utf-8-sig")
    return StreamingResponse(
        io.BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="original_cleaned_emails.csv"'
        },
    )
