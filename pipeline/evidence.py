"""Parse issuer material conservatively and archive raw documents by SHA-256."""
import hashlib
import io
import os
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from requests import Session
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

AGENT = "MFAPIsETL"
FEE = re.compile(
    r"^(joining|annual|renewal|membership|annual subscription)\s*(?:fees?)?\s*[:|–-]?\s*"
    r"(?:(?:₹|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)|(nil|zero))\s*((?:\+|plus|excluding).*?)?$",
    re.I,
)
AMOUNT = r"(?:₹|INR|Rs\.?)\s*([\d,]+(?:\.\d{1,2})?)"
NEGATIVE_AMOUNT = re.compile(
    r"(?:salary|income|fee)s?\s*(?:[:|]\s*(?:(?:INR|Rs\.?|₹)\s*)?|[-–]?\s*(?:INR|Rs\.?|₹)\s*)-\d",
    re.I,
)
ELIGIBILITY = {
    "minimum_monthly_salary": rf"minimum monthly salary\s*[:|-]?\s*{AMOUNT}",
    "minimum_annual_income": rf"minimum annual income\s*[:|-]?\s*{AMOUNT}",
    "minimum_age": r"minimum age\s*[:|-]?\s*(\d+)\s*years?",
    "maximum_age": r"maximum age\s*[:|-]?\s*(\d+)\s*years?",
}


def parse(lines):
    fields = dict.fromkeys(("joining_fee", "annual_fee", *ELIGIBILITY, "employment_type"))
    evidence, rewards, benefits, offers, issues = {}, [], [], [], []

    def put(key, value, line):
        if key in evidence and fields[key] != value:
            issues.append("conflicting " + key)
        else:
            fields[key] = value
        evidence.setdefault(key, []).append(line)

    for raw in dict.fromkeys(lines):
        line = " ".join(raw.strip(" *-").split())
        if NEGATIVE_AMOUNT.search(line):
            issues.append("negative salary or fee")
        fee = FEE.fullmatch(line)
        if fee:
            field = "joining_fee" if fee[1].lower() == "joining" else "annual_fee"
            if fee[1].lower() == "membership":
                issues.append("membership period requires review")
                continue
            put(field, float((fee[2] or "0").replace(",", "")), line)
        for key, pattern in ELIGIBILITY.items():
            match = re.fullmatch(pattern, line, re.I)
            if match:
                put(key, int(match[1]) if key.endswith("age") else float(match[1].replace(",", "")), line)
        employment = re.fullmatch(r"employment type\s*[:|]\s*(salaried|self[- ]employed)", line, re.I)
        if employment:
            put("employment_type", employment[1].lower().replace(" ", "-"), line)
        cashback = re.fullmatch(
            r"(\d+(?:\.\d+)?)% cashback on (.+?)(?:, capped at " + AMOUNT + r" per month)?[.]?",
            line,
            re.I,
        )
        points = re.fullmatch(r"(\d+) reward points? per " + AMOUNT + r" spent on (.+)", line, re.I)
        if cashback:
            rate = float(cashback[1])
            if rate > 100:
                issues.append("invalid cashback percentage")
            else:
                rewards.append(
                    dict(
                        reward_type="cashback",
                        reward_rate=rate,
                        reward_unit="percent",
                        spend_category=cashback[2],
                        monthly_cap=float(cashback[3].replace(",", "")) if cashback[3] else None,
                        exclusions=None,
                        evidence=line,
                    )
                )
        if points:
            rewards.append(
                dict(
                    reward_type="points",
                    reward_rate=int(points[1]),
                    reward_unit="points per INR " + points[2],
                    spend_category=points[3],
                    monthly_cap=None,
                    exclusions=None,
                    evidence=line,
                )
            )
        for kind in ("lounge", "fuel", "dining", "shopping"):
            if len(line) <= 500 and re.search(r"\b" + kind + r"\b", line, re.I) and re.search(r"\d", line):
                benefits.append(dict(benefit_type=kind, benefit_description=line, frequency=None, conditions=line))
        if re.match(r"merchant offer\s*:", line, re.I):
            offers.append(dict(description=line))
    if fields["minimum_age"] and fields["maximum_age"] and fields["minimum_age"] > fields["maximum_age"]:
        issues.append("invalid age range")
    return dict(**fields, rewards=rewards, benefits=benefits, merchant_offers=offers, evidence=evidence), sorted(
        set(issues)
    )


def document(body, pdf=False, source=None, links=None):
    if pdf:
        import pdfplumber

        with pdfplumber.open(io.BytesIO(body)) as doc:
            lines = []
            for page in doc.pages:
                page_text = page.extract_text() or ""
                lines.extend(page_text.splitlines())
                if "Renewal Fee" in page_text and "Credit Card Name" in page_text:
                    for table in page.extract_tables():
                        for cells in table:
                            lines.append(" ".join(" ".join((cell or "").split()) for cell in cells))
            return lines
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(body, "html.parser")
    for tag in soup.select(
        'script, style, nav, header, footer, aside, form, [class*="cardListing__"], #CreditCardChild, #explore_more'
    ):
        tag.decompose()
    region = soup.select_one("main") or soup.body or soup
    if links is not None and source:
        from pipeline.enrichment import product_links

        links.update(product_links(region, source))
    for row in region.select("tr"):
        row.replace_with(" | ".join(cell.get_text(" ", strip=True) for cell in row.select("th, td")) + "\n")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    return [title, *region.stripped_strings]


class ArchiveStore:
    """Persist raw HTML/PDF documents by SHA-256 locally and optionally to S3-compatible object storage."""

    def __init__(self, local_dir, bucket=None, prefix=None, endpoint_url=None, region_name=None, s3_client=None):
        configured_dir = os.getenv("ARCHIVE_DIR")
        self.local_dir = Path(configured_dir) if configured_dir and local_dir is None else Path(local_dir)
        self.bucket = bucket if bucket is not None else os.getenv("ARCHIVE_S3_BUCKET")
        raw_prefix = prefix if prefix is not None else os.getenv("ARCHIVE_S3_PREFIX", "raw")
        self.prefix = raw_prefix.strip("/")
        self.endpoint_url = endpoint_url if endpoint_url is not None else os.getenv("ARCHIVE_S3_ENDPOINT_URL")
        self.region_name = region_name if region_name is not None else os.getenv("ARCHIVE_S3_REGION")
        self._s3 = s3_client

    def _client(self):
        if self._s3 is None:
            import boto3

            kwargs = {}
            if self.endpoint_url:
                kwargs["endpoint_url"] = self.endpoint_url
            if self.region_name:
                kwargs["region_name"] = self.region_name
            self._s3 = boto3.client("s3", **kwargs)
        return self._s3

    def object_key(self, digest, ext):
        leaf = f"{digest[:2]}/{digest}{ext}"
        return f"{self.prefix}/{leaf}" if self.prefix else leaf

    def put(self, digest, ext, body, content_type):
        self.local_dir.mkdir(parents=True, exist_ok=True)
        local_path = self.local_dir / f"{digest}{ext}"
        if not local_path.exists():
            local_path.write_bytes(body)
        if not self.bucket:
            return str(local_path)
        key = self.object_key(digest, ext)
        client = self._client()
        exists = False
        try:
            client.head_object(Bucket=self.bucket, Key=key)
            exists = True
        except Exception:
            exists = False
        if not exists:
            client.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type)
        return f"s3://{self.bucket}/{key}"


class Collector:
    def __init__(self, archive, archive_store=None):
        self.archive = Path(os.getenv("ARCHIVE_DIR") or archive)
        self.store = archive_store or ArchiveStore(self.archive)
        self.session = Session()
        self.session.headers.update({"User-Agent": AGENT})
        retry = Retry(total=3, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.rules = {}
        self.links = {}
        self.archive_paths = {}

    def archive_path(self, digest):
        return self.archive_paths.get(digest)

    def fetch(self, url, redirects=0):
        host = urlsplit(url)
        if host.scheme != "https" or not host.hostname:
            raise ValueError("expected official HTTPS source")
        root = "https://" + host.netloc
        if root not in self.rules:
            self.rules[root] = None
            response = self.session.get(root + "/robots.txt", timeout=(6, 20), allow_redirects=False)
            rules = RobotFileParser()
            loc = (response.headers.get("Location") or "").lower()
            is_soft_404 = response.is_redirect and ("404" in loc)
            if response.status_code != 404 and not is_soft_404:
                if response.status_code != 200:
                    raise ValueError("robots policy unavailable")
                rules.parse(response.text.splitlines())
            else:
                rules.parse([])
            self.rules[root] = rules
        if self.rules[root] is None:
            raise ValueError("issuer robots policy unavailable after retries")
        if not self.rules[root].can_fetch(AGENT, url):
            raise ValueError("source disallows collection")
        response = self.session.get(url, timeout=(6, 25), allow_redirects=False)
        if response.is_redirect:
            target = urljoin(url, response.headers["Location"])
            if redirects >= 4 or urlsplit(target).netloc != host.netloc or urlsplit(target).scheme != "https":
                raise ValueError("review redirected source URL: " + target)
            return self.fetch(target, redirects + 1)
        if response.status_code != 200:
            raise ValueError("source HTTP " + str(response.status_code))
        body = response.content
        pdf = body.startswith(b"%PDF-")
        if not pdf and "html" not in response.headers.get("Content-Type", "").lower():
            raise ValueError("unsupported response type")
        digest = hashlib.sha256(body).hexdigest()
        ext = ".pdf" if pdf else ".html"
        content_type = "application/pdf" if pdf else "text/html; charset=utf-8"
        self.archive_paths[digest] = self.store.put(digest, ext, body, content_type)
        self.links = {}
        return document(body, pdf, url, self.links), digest, "pdf" if pdf else "html"
