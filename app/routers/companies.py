from fastapi import APIRouter, Depends

from app.core.security import get_current_user
from app.models.user import User
from app.schemas.company_finder import (
    CompanySearchRequest,
    CompanySearchResponse,
    WebsiteScanRequest,
)
from app.services.company_finder import find_tech_companies_in_city, scan_company_websites

router = APIRouter(prefix="/companies", tags=["Company Finder"])


@router.post("/search", response_model=CompanySearchResponse)
async def search_tech_companies(
    payload: CompanySearchRequest,
    current_user: User = Depends(get_current_user),
) -> CompanySearchResponse:
    return await find_tech_companies_in_city(
        city=payload.city,
        keyword=payload.keyword,
        limit=payload.limit,
        hiring_only=payload.hiring_only,
    )


@router.post("/scan-websites", response_model=CompanySearchResponse)
async def scan_websites_for_hiring_emails(
    payload: WebsiteScanRequest,
    current_user: User = Depends(get_current_user),
) -> CompanySearchResponse:
    return await scan_company_websites(
        websites=payload.websites,
        hiring_only=payload.hiring_only,
    )
