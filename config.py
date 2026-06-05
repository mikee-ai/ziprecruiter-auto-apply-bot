"""ZipRecruiter bot config — profile data, search params, caps."""

PROFILE = {
    "first_name": "Mikee",
    "last_name": "Shattuck",
    "full_name": "Mikee Shattuck",
    "email": "mikee@mikee.ai",
    "phone": "5037840228",
    "phone_formatted": "503-784-0228",
    "city": "Winter Garden",
    "state": "FL",
    "state_full": "Florida",
    "zip": "34787",
    "country": "United States",
    "linkedin": "https://linkedin.com/in/mikee-shattuck",
    "github": "https://github.com/mikee-ai",
    "website": "https://mikee.ai",
    "work_authorized_us": True,
    "require_sponsorship": False,
    "willing_to_relocate": False,
    "remote_only": True,
    "years_experience": 14,
    "current_title": "Founder & AI Systems Architect",
    "current_company": "Mikee AI",
}

KEYWORDS = [
    # Executive marketing
    "Chief Marketing Officer",
    "CMO",
    "Chief Growth Officer",
    "VP Marketing",
    "VP of Marketing",
    "Vice President Marketing",
    "VP Growth",
    "VP of Growth",
    # Heads
    "Head of Marketing",
    "Head of Growth",
    "Head of Demand Generation",
    "Head of Performance Marketing",
    "Head of Paid Media",
    "Head of Brand",
    # Senior directors
    "Senior Director Marketing",
    "Sr Director Marketing",
    "Senior Director of Marketing",
    "Senior Director of Growth",
    # Directors
    "Marketing Director",
    "Director of Marketing",
    "Director of Growth",
    "Director of Demand Generation",
    "Director of Performance Marketing",
    "Director of Brand",
    "Director of Brand Marketing",
    "Director of Digital Marketing",
    "Director of Paid Media",
    "Director of Acquisition",
    "Director of Customer Acquisition",
    "Marketing Operations Director",
    # Senior IC / lead
    "Senior Marketing Manager",
    "Senior Growth Manager",
    "Senior Performance Marketing Manager",
    "Senior Media Buyer",
    "Group Marketing Manager",
    "Principal Marketing Manager",
    "Lead Marketing Manager",
    "Lead Growth Marketer",
    "Senior Demand Generation Manager",
    "Senior Paid Media Manager",
    # Added AI/B2B/product/lifecycle expansions
    "AI Marketing Manager",
    "AI Product Marketing Manager",
    "AI Growth Manager",
    "Director of AI Marketing",
    "MarTech Director",
    "Director MarTech",
    "Senior Product Marketing Manager",
    "Director of Product Marketing",
    "VP Product Marketing",
    "Principal Product Marketing Manager",
    "B2B Marketing Director",
    "SaaS Marketing Director",
    "Director of B2B Marketing",
    "Senior B2B Marketing Manager",
    "Director of SaaS Marketing",
    "Director of Lifecycle Marketing",
    "Senior Lifecycle Marketing Manager",
    "Director of Revenue Marketing",
    "Director of Content Marketing",
    "Senior Content Marketing Manager",
    "Director of Marketing Strategy",
    "Director of Customer Marketing",
    "Director of Partner Marketing",
    "Director of Field Marketing",
    "Senior Marketing Operations Manager",
    "Marketing Operations Lead",
]

LOCATION = "Remote"
DAILY_CAP = 2000
MIN_DELAY_S = 8
MAX_DELAY_S = 25
SEARCH_PAGE_MAX = 10

PROFILE_DIR = "/home/mikeeshattuk/zr-bot/profile"
DB_PATH = "/home/mikeeshattuk/zr-bot/applications.db"
RESUME_PATH = "/home/mikeeshattuk/zr-bot/resume.txt"
LOG_PATH = "/home/mikeeshattuk/zr-bot/bot.log"
