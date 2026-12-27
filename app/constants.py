"""
Application-wide constants for category management and database configuration.
"""

from typing import Literal, get_args

# Valid listing categories — single source of truth.
# ListingCategory is the typing form (use it for Literal annotations / Pydantic
# fields); LISTING_CATEGORIES is the runtime list, derived from it so the two
# can never drift apart.
ListingCategory = Literal["homes", "books", "clothes", "caravans", "others"]
LISTING_CATEGORIES = list(get_args(ListingCategory))

# Categories open on the site. Keep in step with `live` in swapwithus-web/src/constants/categories.ts.
# A category that isn't live (homes, caravans for now) can't be created, edited, viewed, searched,
# browsed, favorited or asked for, and is left out of My Listings and profiles. Its rows stay in the
# database; owners can still delete them, and admin pages still see everything.
# To open a category: add it here (and in the frontend).
LIVE_CATEGORIES = ["books", "clothes", "others"]
CATEGORY_NOT_OPEN = "This category isn't open yet"

# What the owner wants in return. Not for homes: homes can't be given away for free.
# (Different from exchange_method, which is how the item gets there: pickup or shipping.)
#   swap          the owner wants something back (the default, what every listing was before)
#   free          just take it
#   swap_or_free  a swap is nice, but it's fine to just take it
OfferType = Literal["swap", "free", "swap_or_free"]
OFFER_TYPE_CATEGORIES = ["books", "clothes", "caravans", "others"]

# Where a listing is in its life. Listings never change owner: when a swap completes they get
# a status and are hidden from browse (see migration a7b8c9d0e1f2).
#   published  available, shown in browse     paused  hidden by the owner for a while
#   swapped    swapped away for good          given   given away for free
#   lent       lent out, comes back           draft   not finished (nothing creates it yet)
#   removed    taken down by an admin; only an admin can restore it
ListingStatus = Literal["draft", "published", "paused", "swapped", "given", "lent", "removed"]
# The only statuses an owner can set by editing a listing. swapped/given/lent come from a
# completed swap, and lent goes back to published through "mark as returned".
OwnerSettableStatus = Literal["published", "paused"]
# Listings that are part of swap history: hidden from browse and can't be deleted
HISTORY_STATUSES = ("swapped", "given", "lent")
# Statuses the owner can't change by editing the listing
OWNER_LOCKED_STATUSES = (*HISTORY_STATUSES, "removed")
# Swaps of these are a stay or a trip: the listing stays published after the swap
TEMPORARY_SWAP_CATEGORIES = ("homes", "caravans")

# Categories the search box covers. Homes are not part of the first version, so they have
# no search columns (see migration e1f2a3b4c5d6).
SEARCH_CATEGORIES = ("books", "clothes", "caravans", "others")

ACCOUNT_HAS_NO_EMAIL = (
    "Your login didn't share an email address. Please sign up with one, or allow access to it."
)

# 422 when the profile form sends a photo address: photos are set only by uploading one
PHOTO_ONLY_BY_UPLOAD = "Upload a photo to change it; a photo address can't be set directly."

# 403 for listing, messaging, swapping, reviews and wishlists until the email is confirmed.
# The frontend can match its start ("Please confirm your email address first") or the 403.
EMAIL_NOT_VERIFIED = (
    "Please confirm your email address first: open the link in the email we sent you. "
    "Didn't get it? Click \"Resend email\" at the top of the page or in Profile > Settings."
)

# Valid table names (includes listings categories + supporting tables)
VALID_TABLE_NAMES = ["homes", "books", "clothes", "caravans", "others", "users", "listings"]

# JSONB fields by table for query builder
JSONB_FIELDS_BY_TABLE = {
    "homes": {"amenities", "car_details"},
    "books": set(),
    "clothes": set(),
    "caravans": set(),
    "others": set(),
    "users": set(),
}

# Listing fields concatenated into the searchable text per category, used by the
# wishlist matcher to keyword-match new listings against active wishlists.
SEARCHABLE_FIELDS_BY_CATEGORY = {
    "books": ["title", "author", "description", "genre_tags"],
    "clothes": ["title", "brand", "color", "material", "description"],
    "caravans": ["title", "make", "model", "description"],
    "homes": ["title", "description"],
    "others": ["title", "item_type", "brand", "model", "description"],
}

# Guard against silent drift: every listing category must have searchable fields,
# otherwise wishlist keyword matching for that category would quietly never match.
_missing_searchable = set(LISTING_CATEGORIES) - set(SEARCHABLE_FIELDS_BY_CATEGORY)
assert not _missing_searchable, (
    f"SEARCHABLE_FIELDS_BY_CATEGORY is missing categories: {_missing_searchable}. "
    "Add them or wishlist matching will silently fail for those categories."
)


# Languages a user can list on their profile: ISO 639-1 code -> English name.
# The database stores the code ("fi"); the frontend shows the name, in the site's language.
LANGUAGES = {
    "aa": "Afar",
    "ab": "Abkhazian",
    "ae": "Avestan",
    "af": "Afrikaans",
    "ak": "Akan",
    "am": "Amharic",
    "an": "Aragonese",
    "ar": "Arabic",
    "as": "Assamese",
    "av": "Avaric",
    "ay": "Aymara",
    "az": "Azerbaijani",
    "ba": "Bashkir",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bi": "Bislama",
    "bm": "Bambara",
    "bn": "Bengali",
    "bo": "Tibetan",
    "br": "Breton",
    "bs": "Bosnian",
    "ca": "Catalan",
    "ce": "Chechen",
    "ch": "Chamorro",
    "co": "Corsican",
    "cr": "Cree",
    "cs": "Czech",
    "cu": "Church Slavic",
    "cv": "Chuvash",
    "cy": "Welsh",
    "da": "Danish",
    "de": "German",
    "dv": "Dhivehi",
    "dz": "Dzongkha",
    "ee": "Ewe",
    "el": "Greek",
    "en": "English",
    "eo": "Esperanto",
    "es": "Spanish",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "ff": "Fulah",
    "fi": "Finnish",
    "fj": "Fijian",
    "fo": "Faroese",
    "fr": "French",
    "fy": "Western Frisian",
    "ga": "Irish",
    "gd": "Scottish Gaelic",
    "gl": "Galician",
    "gn": "Guarani",
    "gu": "Gujarati",
    "gv": "Manx",
    "ha": "Hausa",
    "he": "Hebrew",
    "hi": "Hindi",
    "ho": "Hiri Motu",
    "hr": "Croatian",
    "ht": "Haitian Creole",
    "hu": "Hungarian",
    "hy": "Armenian",
    "hz": "Herero",
    "ia": "Interlingua",
    "id": "Indonesian",
    "ie": "Interlingue",
    "ig": "Igbo",
    "ii": "Sichuan Yi",
    "ik": "Inupiaq",
    "io": "Ido",
    "is": "Icelandic",
    "it": "Italian",
    "iu": "Inuktitut",
    "ja": "Japanese",
    "jv": "Javanese",
    "ka": "Georgian",
    "kg": "Kongo",
    "ki": "Kikuyu",
    "kj": "Kuanyama",
    "kk": "Kazakh",
    "kl": "Kalaallisut",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "kr": "Kanuri",
    "ks": "Kashmiri",
    "ku": "Kurdish",
    "kv": "Komi",
    "kw": "Cornish",
    "ky": "Kyrgyz",
    "la": "Latin",
    "lb": "Luxembourgish",
    "lg": "Ganda",
    "li": "Limburgish",
    "ln": "Lingala",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lu": "Luba-Katanga",
    "lv": "Latvian",
    "mg": "Malagasy",
    "mh": "Marshallese",
    "mi": "Maori",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mr": "Marathi",
    "ms": "Malay",
    "mt": "Maltese",
    "my": "Burmese",
    "na": "Nauru",
    "nb": "Norwegian Bokmål",
    "nd": "North Ndebele",
    "ne": "Nepali",
    "ng": "Ndonga",
    "nl": "Dutch",
    "nn": "Norwegian Nynorsk",
    "no": "Norwegian",
    "nr": "South Ndebele",
    "nv": "Navajo",
    "ny": "Chichewa",
    "oc": "Occitan",
    "oj": "Ojibwe",
    "om": "Oromo",
    "or": "Odia",
    "os": "Ossetian",
    "pa": "Punjabi",
    "pi": "Pali",
    "pl": "Polish",
    "ps": "Pashto",
    "pt": "Portuguese",
    "qu": "Quechua",
    "rm": "Romansh",
    "rn": "Kirundi",
    "ro": "Romanian",
    "ru": "Russian",
    "rw": "Kinyarwanda",
    "sa": "Sanskrit",
    "sc": "Sardinian",
    "sd": "Sindhi",
    "se": "Northern Sami",
    "sg": "Sango",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sm": "Samoan",
    "sn": "Shona",
    "so": "Somali",
    "sq": "Albanian",
    "sr": "Serbian",
    "ss": "Swati",
    "st": "Southern Sotho",
    "su": "Sundanese",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "tg": "Tajik",
    "th": "Thai",
    "ti": "Tigrinya",
    "tk": "Turkmen",
    "tl": "Tagalog",
    "tn": "Tswana",
    "to": "Tongan",
    "tr": "Turkish",
    "ts": "Tsonga",
    "tt": "Tatar",
    "tw": "Twi",
    "ty": "Tahitian",
    "ug": "Uyghur",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "uz": "Uzbek",
    "ve": "Venda",
    "vi": "Vietnamese",
    "vo": "Volapük",
    "wa": "Walloon",
    "wo": "Wolof",
    "xh": "Xhosa",
    "yi": "Yiddish",
    "yo": "Yoruba",
    "za": "Zhuang",
    "zh": "Chinese",
    "zu": "Zulu",
}
LANGUAGE_CODES = frozenset(LANGUAGES)
MAX_PROFILE_LANGUAGES = 10

# Chats of a deleted account stay readable for the other person this many days, then Firestore
# deletes them by itself (TTL on expire_at, see app/services/chat_cleanup.py)
CHAT_KEEP_DAYS = 90
