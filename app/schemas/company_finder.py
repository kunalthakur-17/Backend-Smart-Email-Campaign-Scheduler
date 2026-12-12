from pydantic import BaseModel, Field


class CompanySearchRequest(BaseModel):
    city: str = Field(min_length=2, max_length=120)
    keyword: str = Field(default="software", max_length=80)
    limit: int | None = Field(default=20, ge=5, le=500)
    hiring_only: bool = False


class WebsiteScanRequest(BaseModel):
    websites: list[str] = Field(min_length=1, max_length=100)
    hiring_only: bool = False


class DiscoveredCompany(BaseModel):
    company_name: str
    city: str = ""
    website: str | None = None
    domain: str | None = None
    emails: list[str] = Field(default_factory=list)
    hiring_emails: list[str] = Field(default_factory=list)
    primary_email: str | None = None
    source: str
    careers_url: str | None = None


class CompanySearchResponse(BaseModel):
    city: str
    keyword: str
    total_found: int
    with_emails_count: int
    with_hiring_emails_count: int = 0
    companies: list[DiscoveredCompany]
