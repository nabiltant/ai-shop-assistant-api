"""Turn a user message into an Intent: chat | research | schedule.

LLM when configured (LLM_*), otherwise rule-based. The rule-based path is what runs in production today, so it
has to be good on its own:
  - small talk (greetings, thanks, "how are you", "what can you do", help) and general questions -> chat
  - anything about a product (category nouns, brands, model numbers, budgets, shopping verbs) -> research
    (research is only OFFERED to the user; it starts when they accept it)
  - recurring requests ("every morning check the XM5 price") -> schedule
"""

import logging
import re
from typing import TYPE_CHECKING

from app.config import get_settings
from app.core import budget, llm, relevance
from app.core.schemas import Intent, ScheduleDraft, parse_price

if TYPE_CHECKING:
    from app.core.context import ConversationContext

log = logging.getLogger(__name__)

# ------------------------------------------------------------------ budget / currency
_CUR_WORDS = budget.CUR_WORDS
_BUDGET = re.compile(
    r"(?P<kw>under|below|less than|cheaper than|max(?:imum)?|up to|upto|<|budget(?: of| is)?|for|around|about|"
    r"within|unter|bis|moins de)\s*"
    r"(?P<cur1>ca\$|c\$|[€$£₹])?\s*(?P<num>\d[\d.,]*)\s*(?P<k>k\b)?"
    r"(?!\s*(?:hours?|hrs?|h\b|mins?|minutes?|days?|weeks?|months?|years?|kg|g\b|cm|mm|inch|inches|lbs?|"
    r"watts?|people|persons|kids|%|am\b|pm\b))"
    r"\s*(?P<cur2>" + _CUR_WORDS + r")?",
    re.IGNORECASE,
)
_AMOUNT = re.compile(
    r"(?:(?P<cur1>ca\$|c\$|[€$£₹])\s*(?P<num1>\d[\d.,]*)(?P<k1>k\b)?"
    r"|(?P<num2>\d[\d.,]*)\s*(?P<k2>k\b)?\s*(?P<cur2>" + _CUR_WORDS + r")(?![a-z]))",
    re.IGNORECASE,
)
_CURRENCY = {"€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR", "$": "USD", "usd": "USD", "dollar": "USD",
             "dollars": "USD", "bucks": "USD", "£": "GBP", "gbp": "GBP", "pound": "GBP", "pounds": "GBP",
             "₹": "INR", "inr": "INR", "rs": "INR", "rs.": "INR", "rupee": "INR", "rupees": "INR",
             "cad": "CAD", "ca$": "CAD", "c$": "CAD", "mad": "MAD", "dh": "MAD", "dhs": "MAD", "dirham": "MAD",
             "dirhams": "MAD"}

# ------------------------------------------------------------------ schedule
_SCHEDULE = re.compile(
    r"\b(every\s+(day|morning|evening|night|week|weekday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|daily|weekly|each\s+(day|week|morning)|remind me)\b",
    re.IGNORECASE,
)
_SCHEDULE_ACTION = re.compile(r"\b(check|track|price|prices|deal|deals|watch|monitor|alert|notify|remind|tell me|"
                              r"search|find|look|compare|cheaper|drop|drops)\b", re.IGNORECASE)
_DAYS = {"sunday": 0, "monday": 1, "tuesday": 2, "wednesday": 3, "thursday": 4, "friday": 5, "saturday": 6}

# ------------------------------------------------------------------ small talk
_GREET = (r"(hi+|hello+|hey+|hiya|heya|yo|howdy|hallo|salut|salam|bonjour|bonsoir|hola|ciao|servus|moin|"
          r"greetings|marhaba|ahlan|coucou|guten\s+(tag|morgen|abend)|buenos\s+d[ií]as|buenas|"
          r"salam\s+(alaykoum|alaikum|aleikum|alikoum)|as+alamu\s+alaykum|"
          r"مرحبا|السلام\s+عليكم|سلام|اهلا|أهلا|صباح\s+الخير|مساء\s+الخير|"
          r"good\s+(morning|afternoon|evening|day))")
_SMALL_TALK: list[tuple[str, re.Pattern]] = [
    # complaints about the assistant itself ("why do you repeat", "you are not smart"): apologise, explain
    ("meta", re.compile(
        r"\b(repeat(ing|s|ed)?(?!\s+(the\s+|my\s+|that\s+)?(search|research|order|query))|repetitive|"
        r"(the\s+)?same\s+(message|messages|answer|answers|reply|replies|text|response)|"
        r"again\s+and\s+again|copy\s*paste|not\s+(smart|helpful|working|listening|understanding|clever)|"
        r"stupid|dumb|useless|idiot|"
        r"(you|u)\s+(don'?t|do\s+not|didn'?t|did\s+not|can'?t|cannot)\s+(understand|get\s+it|listen|help|read)|"
        r"(that'?s|this\s+is|you'?re|you\s+are|ur)\s+(wrong|bad|annoying|terrible|weird|broken|confusing)|"
        r"makes?\s+no\s+sense|what\s+are\s+you\s+(talking|saying)|answer\s+(me|my\s+question)|"
        r"r[ée]p[èe]tes?|pas\s+intelligent|tu\s+comprends\s+pas|wiederholst|nicht\s+schlau|repites|"
        r"تكرر|نفس\s+الكلام|لا\s+تفهم|غبي)",
        re.IGNORECASE)),
    ("confused", re.compile(r"^\W*(\?+|huh|what|wut|eh|hein|quoi|wie\s+bitte|que|qué|ماذا|شنو)\W*$", re.IGNORECASE)),
    ("bot", re.compile(r"\b(are|r)\s+(you|u)\s+(a\s+|an\s+)?(bot|robot|human|real|real\s+person|ai|machine|"
                       r"chatgpt|person)\b|\bt'?es\s+un\s+(robot|bot)\b|هل\s+أنت\s+(روبوت|انسان|إنسان)",
                       re.IGNORECASE)),
    ("greeting", re.compile(rf"^\W*{_GREET}(\s+(there|everyone|all|friend|buddy|bot|assistant|again|bro|man|dude|"
                            r"mate|sis|habibi|khouya|sahbi|boss))?[\s\W]*$", re.IGNORECASE)),
    ("thanks", re.compile(r"\b(thanks?|thank\s+(you|u)|thx|ty|cheers|appreciate it|merci|danke|gracias|"
                          r"chokran|shukran)\b|شكرا|شكراً", re.IGNORECASE)),
    ("bye", re.compile(r"^\W*(bye+|goodbye|good\s*night|see\s+(you|ya)|cya|later)\b", re.IGNORECASE)),
    ("how_are_you", re.compile(r"\b(how\s+(are|r)\s+(you|u)|how'?s\s+it\s+going|how\s+are\s+things|what'?s\s+up|"
                               r"wassup|sup\b|how\s+do\s+you\s+do|how\s+is\s+your\s+day)", re.IGNORECASE)),
    ("about", re.compile(r"\b(who\s+are\s+you|what\s+are\s+you|what\s+can\s+you\s+do|what\s+do\s+you\s+do|"
                         r"how\s+do\s+you\s+work|how\s+does\s+(this|it|the\s+app)\s+work|what\s+is\s+this|"
                         r"your\s+name|"
                         r"what\s+(else\s+)?can\s+i\s+(do|ask)|introduce\s+yourself)", re.IGNORECASE)),
    ("help", re.compile(r"^\W*(help|help\s+me|i\s+need\s+(some\s+)?help|can\s+you\s+help(\s+me)?|support|"
                        r"how\s+do\s+i\s+use\s+(this|it|the\s+app)|what\s+should\s+i\s+(say|ask|type))[\s\W]*$",
                        re.IGNORECASE)),
    ("ack", re.compile(r"^\W*(ok(ay)?|k|cool|nice|great|perfect|awesome|got\s+it|alright|sure|fine|good|lol|haha+|"
                       r"wow|yes|yeah|yep|no|nope|nah|hmm+)[\s\W]*$", re.IGNORECASE)),
]
_QUESTION = re.compile(r"^\W*(what|why|how|who|when|where|is|are|can|could|do|does|did|should|would|will|explain|"
                       r"tell\s+me)\b", re.IGNORECASE)

# ------------------------------------------------------------------ product signals
_SHOP_VERBS = re.compile(
    r"\b(buy|buying|purchase|order|shop(ping)?\s+for|find|search(ing)?\s+for|look(ing)?\s+for|compare|comparing|"
    r"recommend|recommendation|suggest|suggestion|need|want|get\s+me|price\s+of|prices?\s+for|how\s+much\s+(is|are|"
    r"does|do)|cheapest|best|top\s+\d+|deals?\s+(on|for)|alternative\s+to|vs\.?|versus|worth\s+(it|buying)|"
    r"should\s+i\s+(buy|get)|gift\s+for|upgrade\s+my|replace\s+my|in\s+stock|"
    # French / German / Spanish / Darija shopping verbs
    r"je\s+cherche|cherche|je\s+veux|je\s+voudrais|j'aimerais|j'ai\s+besoin|besoin\s+d|acheter|trouve[rz]?\s+moi|"
    r"ich\s+suche|ich\s+brauche|ich\s+m[öo]chte|kaufen|busco|quiero|necesito|comprar|bghit|bghina)\b",
    re.IGNORECASE,
)
# French / German / Spanish filler removed from the search terms (only when the message is in that language)
_FILLER_I18N = re.compile(
    r"(?<![\w'])(?:l|d|j|qu)'|\b(je|cherche|veux|voudrais|aimerais|ai|besoin|de|du|des|un|une|le|la|les|acheter|"
    r"trouver|trouvez|moi|svp|s'il|vous|plait|plaît|pour|meilleure?s?|pas\s+cher|ich|suche|brauche|m[öo]chte|kaufen|"
    r"eine?[nmr]?|der|die|das|bitte|gute[nr]?|g[üu]nstige[nr]?|busco|quiero|necesito|comprar|una?|unos|unas|el|los|"
    r"las|por\s+favor|mejor(es)?|barat[oa]s?|bghit|bghina|chi)\b",
    re.IGNORECASE,
)
# a short message made of these is not a product name ("I'm bored", "not now", "test")
_NOT_NOUN_PHRASE = {
    "i", "you", "u", "he", "she", "we", "they", "me", "im", "i'm", "am", "is", "are", "was", "were", "be", "been",
    "do", "does", "did", "don't", "dont", "can", "can't", "cant", "will", "won't", "would", "should", "have",
    "has", "had", "not", "it's", "its", "that's", "there", "here", "yes", "no", "ok", "okay", "lol", "haha",
    "bored", "tired", "sad", "happy", "angry", "test", "testing", "nothing", "nevermind", "never", "mind",
    "maybe", "later", "now", "why", "how", "what", "who", "when", "where", "please", "sorry", "bot", "robot",
    "stupid", "dumb", "smart", "hi", "hello", "hey", "bye", "thanks", "thank", "joke", "weather", "news",
    "love", "hate", "fine", "good", "bad", "cool", "nice", "wow", "oops", "idk", "dunno", "whatever", "again",
    "wait", "stop", "start", "continue", "go", "yo", "ah", "oh", "hmm", "and", "or", "but", "so", "really",
    "same", "this", "that", "it", "them", "him", "her", "your", "yours", "mine",
    "my", "which", "whose", "because", "isn't", "isnt", "aren't", "wasn't", "doesn't", "didn't", "wrong", "right",
    "logical", "sense", "makes", "make", "made", "look", "looks", "think", "feel", "say", "said", "mean", "means",
    "compared", "recommend", "recommended", "rating", "ratings", "reviews", "review", "answer", "answers",
    "mistake", "r", "nope", "none", "neither", "nor", "pas", "ne", "n'", "jamais", "kein",
    "keine", "nicht", "nada", "ma", "machi", "mashi",
}
# shopping verbs that don't make a sentence a product request on their own ("why you recommend the one ...")
_WEAK_VERBS = {"recommend", "recommendation", "suggest", "suggestion", "best", "compare", "comparing", "vs", "vs.",
               "versus", "cheapest", "worth it", "worth buying"}
_TALK_PRONOUNS = {"you", "your", "yours", "u", "ur", "i", "my", "me", "it", "the", "that", "this", "one", "have",
                  "has"}
_TALK_MARKERS = {"why", "how", "what", "which", "who", "because", "not", "no", "isn't", "don't", "doesn't",
                 "didn't", "aren't", "wasn't", "wrong", "logical", "stupid", "is", "are", "was", "were", "do", "does",
                 "did"}

_WANT_TO_DO = re.compile(r"\b(want|need)\s+(to|you\s+to)\s+(?!buy|get|find|purchase|order|compare|replace|upgrade|"
                         r"try|see|know\s+the\s+price)\w+", re.IGNORECASE)

_CATEGORIES: dict[str, list[str]] = {
    "electronics": [
        "phone", "smartphone", "cellphone", "handy", "tablet", "laptop", "chromebook", "ultrabook", "computer", "pc",
        "desktop", "monitor", "tv", "television", "telly", "oled", "qled", "projector", "headphone", "headphones",
        "headset", "earbud", "earbuds", "earphone", "earphones", "speaker", "soundbar", "subwoofer", "amplifier",
        "turntable", "microphone", "camera", "lens", "drone", "webcam", "smartwatch", "smartwatches", "console",
        "controller", "gamepad", "joystick", "keyboard", "trackpad", "printer", "scanner", "router", "modem", "ssd",
        "hdd", "gpu", "cpu", "processor", "motherboard", "ram", "charger", "powerbank", "adapter", "ereader",
        "e-reader", "doorbell", "thermostat", "dashcam", "gps", "nas", "smarthome", "walkie-talkie", "hdmi",
        "usb-c", "airtag", "stylus", "vr",
    ],
    "home": [
        "vacuum", "hoover", "purifier", "humidifier", "dehumidifier", "heater", "fridge", "refrigerator", "freezer",
        "dishwasher", "washer", "dryer", "oven", "microwave", "fryer", "airfryer", "blender", "mixer", "toaster",
        "kettle", "grinder", "juicer", "cooker", "cookware", "pan", "knife", "knives", "mattress", "pillow", "duvet",
        "bed", "sofa", "couch", "chair", "desk", "lamp", "bulb", "shelf", "shelves", "wardrobe", "curtain", "rug",
        "carpet", "towel", "drill", "screwdriver", "mower", "grill", "bbq", "barbecue", "stroller", "pram", "crib",
        "nespresso", "thermos", "bottle", "cutlery", "plates", "mop",
    ],
    "fashion": [
        "shoe", "shoes", "sneaker", "sneakers", "trainers", "boot", "boots", "sandal", "sandals", "heels", "loafers",
        "slippers", "jacket", "coat", "parka", "hoodie", "sweater", "jumper", "shirt", "t-shirt", "tshirt", "jeans",
        "trousers", "pants", "shorts", "dress", "skirt", "blazer", "socks", "underwear", "bra", "swimsuit", "bikini",
        "hat", "cap", "beanie", "scarf", "gloves", "belt", "wallet", "handbag", "backpack", "suitcase", "luggage",
        "sunglasses", "glasses", "jewelry", "jewellery", "necklace", "bracelet", "earrings", "leggings", "tracksuit",
    ],
    "beauty": [
        "perfume", "fragrance", "cologne", "parfum", "lipstick", "mascara", "makeup", "moisturizer", "moisturiser",
        "serum", "sunscreen", "shampoo", "hairdryer", "straightener", "curler", "trimmer", "shaver", "razor",
        "epilator", "toothbrush", "skincare", "lotion", "deodorant",
    ],
    "sports": [
        "bike", "bicycle", "e-bike", "ebike", "scooter", "e-scooter", "treadmill", "dumbbell", "dumbbells",
        "kettlebell", "tent", "helmet", "racket", "racquet", "skateboard", "skis", "snowboard", "surfboard", "kayak",
        "barbell", "weights",
    ],
    "toys": ["toy", "toys", "lego", "doll", "playset", "plush", "teddy"],
    "grocery": ["protein", "supplement", "supplements", "vitamins", "diapers", "nappies", "formula"],
    "other": ["tires", "tyres"],
}
_PHRASES: dict[str, str] = {
    "washing machine": "home", "coffee machine": "home", "coffee maker": "home", "espresso machine": "home",
    "sewing machine": "home", "rowing machine": "sports", "exercise bike": "sports", "yoga mat": "sports",
    "sleeping bag": "sports", "golf club": "sports", "fishing rod": "sports", "soft bait": "sports",
    "board game": "toys",
    "video game": "electronics", "graphics card": "electronics", "hard drive": "electronics",
    "memory card": "electronics", "sd card": "electronics", "power bank": "electronics", "smart watch": "electronics",
    "fitness tracker": "electronics", "air conditioner": "home", "air fryer": "home", "robot vacuum": "home",
    "lawn mower": "home", "car seat": "home", "dog food": "grocery", "cat food": "grocery", "coffee beans": "grocery",
    "nail polish": "beauty", "hair dryer": "beauty", "running shoes": "fashion", "smart home": "electronics",
}
# nouns that are also common verbs / words: only a product with a determiner or adjective in front ("a new watch")
_AMBIGUOUS: dict[str, str] = {
    "watch": "fashion", "mouse": "electronics", "switch": "electronics", "ring": "fashion",
    "fan": "home", "drive": "electronics", "case": "electronics", "light": "home", "iron": "home",
    "game": "toys", "ball": "sports", "table": "home", "pot": "home", "bag": "fashion", "suit": "fashion",
    "screen": "electronics", "cream": "beauty", "mic": "electronics", "tracker": "electronics",
    "notebook": "electronics", "cable": "electronics", "lock": "home", "scale": "home", "coffee": "grocery",
    "wine": "grocery", "card": "electronics", "gift": "other", "trainer": "fashion", "puzzle": "toys",
    "mobile": "electronics",
}
_AMBIG_PLURAL_OK = {"watches", "bags", "cables", "cards", "trainers", "notebooks", "rings", "balls", "tables", "pots",
                    "games", "puzzles", "mics", "trackers", "mice", "mouses", "gifts"}
_DETERMINERS = {"a", "an", "the", "new", "smart", "good", "best", "cheap", "cheapest", "decent", "quality", "gaming",
                "wireless", "bluetooth", "mechanical", "electric", "digital", "portable", "my", "some", "nice",
                "budget", "premium", "used", "refurbished", "external", "usb", "led", "kitchen", "office", "ceiling",
                "floor", "desk", "standing", "travel", "running", "sports", "leather", "gold", "silver", "luxury",
                "kids", "baby", "this", "that", "affordable", "top", "durable"}

_BRANDS = [
    "Apple", "Samsung", "Sony", "Nike", "Adidas", "LG", "Bose", "JBL", "Sennheiser", "Xiaomi", "Huawei", "OnePlus",
    "Google", "Microsoft", "Dell", "HP", "Lenovo", "Asus", "Acer", "MSI", "Logitech", "Razer", "Corsair", "Canon",
    "Nikon", "Fujifilm", "Panasonic", "Philips", "Dyson", "Bosch", "Siemens", "Miele", "DeLonghi", "De'Longhi",
    "KitchenAid", "Puma", "Reebok", "New Balance", "Asics", "Under Armour", "The North Face", "Patagonia", "Levi's",
    "Gucci", "Prada", "Rolex", "Casio", "Seiko", "Garmin", "Fitbit", "Anker", "Beats", "Nintendo", "GoPro", "DJI",
    "Oppo", "Vivo", "Realme", "Motorola", "Nokia", "Honor", "Nothing", "Shure", "Audio-Technica", "Marshall",
    "Sonos", "Bang & Olufsen", "Hisense", "TCL", "Roborock", "iRobot", "Ecovacs", "Tefal", "Ninja", "Braun",
    "Oral-B", "Gillette", "Remington", "Rowenta", "Nespresso", "Smeg", "Vans", "Converse", "Hoka", "On Running",
    "Salomon", "Skechers", "Crocs", "Birkenstock", "Ray-Ban", "Oakley", "Chanel", "Dior", "Lancome", "L'Oreal",
    "Estee Lauder", "Clinique", "Garnier", "Nivea", "Lego", "Playmobil", "Hasbro", "Mattel", "Kindle", "Tile",
    "SteelSeries", "HyperX", "Elgato", "Western Digital", "Seagate", "Kingston", "Crucial", "SanDisk", "Intel",
    "AMD", "Nvidia", "Gigabyte", "Zotac", "Ikea", "Weber", "Thermos", "Stanley", "Tommy Hilfiger", "Calvin Klein",
    "Zara", "Uniqlo", "Columbia", "Jack Wolfskin", "Fossil", "Tissot", "Omega", "Swatch", "Withings", "Polar",
    "Suunto", "Jabra", "Skullcandy", "Soundcore", "Ugreen", "Baseus", "Belkin", "TP-Link", "Netgear", "AVM",
    "Fritzbox", "Epson", "Brother", "Xbox", "PlayStation",
]
# more brands (data only): peripherals / PC / gaming / audio / phones / cameras / network / tools / kitchen / beauty /
# fashion / sports / baby. A brand missing here is still detected as "Brand Model" (see relevance.query_brand).
_BRANDS_MORE = """
Keychron|Ducky|Akko|Leopold|Varmilo|Glorious|Redragon|Royal Kludge|Anne Pro|NuPhy|Wooting|Epomaker|Cherry|Roccat|
Mad Catz|Cooler Master|Lian Li|NZXT|be quiet!|Thermaltake|Noctua|Arctic|Deepcool|Fractal Design|Seasonic|Zalman|
ASRock|EVGA|Sapphire|PowerColor|XFX|PNY|Palit|Gainward|Inno3D|Gamdias|Trust|Genius|A4Tech|Rapoo|Hama|Targus|Wacom|
Huion|XP-Pen|BenQ|ViewSonic|AOC|Iiyama|Eizo|Alienware|Predator|Nitro|Toshiba|Fujitsu|Medion|Chuwi|
Teclast|Lexar|Corsair|Patriot|G.Skill|TeamGroup|ADATA|Transcend|Verbatim|Redmi|Poco|Tecno|Infinix|
Itel|ZTE|Nubia|Fairphone|Blackview|Ulefone|Doogee|Oukitel|Cubot|Umidigi|Meizu|Sharp|Alcatel|Wiko|Condor|Iris|
Beyerdynamic|AKG|1More|QCY|Haylou|Edifier|Harman Kardon|Bowers & Wilkins|Focal|Yamaha|Denon|Pioneer|Onkyo|
Technics|FiiO|Moondrop|Tozo|Ultimate Ears|Tribit|Creative|Behringer|Focusrite|Rode|Blue Yeti|
Fifine|Maono|Insta360|Flywoo|Autel|Parrot|Eachine|iFlight|BetaFPV|SJCAM|Akaso|Tapo|Reolink|Hikvision|Dahua|Ezviz|
Imou|Eufy|Wyze|Ubiquiti|Mikrotik|D-Link|Tenda|Mercusys|Zyxel|Linksys|Cisco|Aruba|Aukey|Romoss|Choetech|Spigen|
Otterbox|Torras|Totu|DeWalt|Makita|Milwaukee|Black+Decker|Einhell|Metabo|Hilti|Ryobi|Hikoki|Karcher|Parkside|Worx|
Festool|Ingco|Stihl|Husqvarna|Dremel|Fluke|Leatherman|Gedore|Wera|Knipex|Moulinex|Russell Hobbs|Kenwood|Krups|
Magimix|Cuisinart|Instant Pot|Breville|Beko|Whirlpool|Candy|Haier|Hoover|Electrolux|AEG|Zanussi|Indesit|Arcelik|
Vestel|Brandt|Midea|Gree|Daikin|Shark|Dreame|Narwal|Bissell|Vileda|Tupperware|Zwilling|WMF|Fissler|Le Creuset|
Lodge|Pyrex|Duralex|Luminarc|Opinel|Victorinox|Joseph Joseph|Brabantia|Calor|Severin|Maybelline|Loreal|NYX|MAC|
Revlon|Rimmel|Catrice|Sephora|The Ordinary|CeraVe|La Roche-Posay|Vichy|Bioderma|Avene|Eucerin|Neutrogena|Olay|Dove|
Pantene|Head & Shoulders|Wella|Schwarzkopf|Kerastase|Moroccanoil|GHD|BaByliss|Colgate|Sensodyne|Lacoste|Hugo Boss|
Davidoff|Paco Rabanne|Versace|Armani|Yves Saint Laurent|Fila|H&M|Mango|Bershka|Pull&Bear|Stradivarius|
Massimo Dutti|Kappa|Umbro|Lee|Wrangler|Diesel|Guess|Michael Kors|Ralph Lauren|Gant|Timberland|Dr. Martens|Clarks|
UGG|Mizuno|Brooks|Saucony|Merrell|Berghaus|Fjallraven|Eastpak|Samsonite|American Tourister|Delsey|Tumi|Longchamp|
Furla|Wilson|Babolat|Yonex|Spalding|Decathlon|Domyos|Quechua|Kalenji|Kipsta|Btwin|Rockrider|Trek|Specialized|
Cannondale|Coros|Amazfit|Zwift|Peloton|NordicTrack|Bowflex|Technogym|Gymshark|Optimum Nutrition|MyProtein|
Muscletech|Dymatize|Fisher-Price|Barbie|Hot Wheels|Nerf|Funko|Bandai|Ravensburger|Clementoni|VTech|Chicco|Graco|
Maxi-Cosi|Joie|Bugaboo|Cybex|Pampers|Huggies|Nuk|Avent|Tommee Tippee|Medela|
"""
_BRANDS += [b.strip() for b in _BRANDS_MORE.replace("\n", "").split("|") if b.strip()]
_BRAND_LOOKUP = {b.lower(): b for b in _BRANDS}
_AMBIGUOUS_BRANDS = {"nothing", "tile", "ninja", "polar", "omega", "honor", "vivo", "stanley", "brother", "apple",
                     "beats", "converse", "columbia", "puma", "google", "microsoft", "weber", "swatch", "vans",
                     "kindle", "tommy hilfiger", "on running", "intel", "amd",
                     # ordinary words that are also brands: only a brand next to a category / model
                     "cherry", "arctic", "sapphire", "glorious", "marshall", "leopold", "poco", "focal", "shark",
                     "trek", "specialized", "wilson", "lee", "wrangler", "diesel", "guess", "mango", "trust", "genius",
                     "creative", "nitro", "predator", "iris", "mac", "dove", "candy", "sage", "head", "total",
                     "nuk", "joie", "gree", "calor", "fila", "kappa", "umbro", "blue yeti", "lodge",
                     "gant", "wera", "tapo", "decathlon", "hama", "medion", "condor", "sharp", "windows"}
# product lines -> brand (also strong product signals)
_LINES = {
    "iphone": "Apple", "ipad": "Apple", "macbook": "Apple", "imac": "Apple", "airpods": "Apple", "airpod": "Apple",
    "galaxy": "Samsung", "pixel": "Google", "playstation": "Sony", "ps4": "Sony", "ps5": "Sony", "xbox": "Microsoft",
    "surface": "Microsoft", "thinkpad": "Lenovo", "ideapad": "Lenovo", "legion": "Lenovo", "zenbook": "Asus",
    "rog": "Asus", "vivobook": "Asus", "xps": "Dell", "alienware": "Dell", "pavilion": "HP", "spectre": "HP",
    "omen": "HP", "kindle": "Amazon", "echo": "Amazon", "rtx": "Nvidia", "gtx": "Nvidia", "geforce": "Nvidia",
    "radeon": "AMD", "ryzen": "AMD", "airmax": "Nike", "jordans": "Nike", "yeezy": "Adidas", "ultraboost": "Adidas",
    "roomba": "iRobot", "vitamix": "Vitamix", "thermomix": "Vorwerk", "steam deck": "Valve", "quest": "Meta",
}
_LINE_STRONG = set(_LINES) - {"kindle", "galaxy", "pixel", "surface", "legion", "echo", "quest", "omen", "spectre"}
_PRETTY = {"iphone": "iPhone", "ipad": "iPad", "macbook": "MacBook", "imac": "iMac", "airpods": "AirPods",
           "playstation": "PlayStation", "xbox": "Xbox", "gopro": "GoPro", "oneplus": "OnePlus",
           "thinkpad": "ThinkPad", "ideapad": "IdeaPad", "zenbook": "ZenBook", "vivobook": "VivoBook",
           "geforce": "GeForce", "airmax": "Air Max", "tv": "TV", "oled": "OLED", "qled": "QLED", "ssd": "SSD",
           "hdd": "HDD", "gpu": "GPU", "cpu": "CPU", "pc": "PC", "usb": "USB", "usb-c": "USB-C", "hdmi": "HDMI",
           "led": "LED", "4k": "4K", "8k": "8K", "5g": "5G", "vr": "VR", "gps": "GPS", "nas": "NAS",
           "bbq": "BBQ", "t-shirt": "T-shirt", "e-bike": "e-bike", "ebike": "e-bike", "ram": "RAM",
           "irobot": "iRobot", "rtx": "RTX", "gtx": "GTX", "rog": "ROG", "xps": "XPS", "ps4": "PS4", "ps5": "PS5"}
_PRETTY |= {k: v for k, v in _BRAND_LOOKUP.items() if " " not in k}
_LINE_SUFFIX = {"pro", "max", "ultra", "plus", "mini", "air", "lite", "se", "fe", "edge", "fold", "flip", "ti",
                "super", "slim", "neo"}

_TOKEN = re.compile(r"[a-z0-9][a-z0-9+\-'&]*", re.IGNORECASE)
_NOT_MODEL = re.compile(
    r"^(\d{1,2}(am|pm|h|hrs?|hours?|mins?|minutes?|s|sec|days?|weeks?|months?|years?|yrs?|x)"
    r"|\d+(st|nd|rd|th)|\d+(k|eur|euros?|usd|gbp|inr|rs|cad|dollars?|bucks|pounds?|rupees?|€|\$|£)"
    r"|\d+[.,]\d+|covid-?19|mp3|mp4|b2b|2fa)$",
    re.IGNORECASE,
)
_UNIT = re.compile(r"^\d+(gb|tb|mb|mah|wh|hz|w|v|inch|in|cm|mm|kg|ml|l|mp|fps|core|cores)$", re.IGNORECASE)

_FILLER = re.compile(
    r"\b(hi+|hello|hey|please|pls|can you|could you|would you|help me|find|show|me|i want|i need|need|want|wanna|"
    r"i would like|"
    r"i'd like|i am|i'm|looking for|look for|shopping for|search(?: for)?|the|a|an|best|good|great|nice|"
    r"cheap(?:est)?|top|buy|purchase|recommend(?:ation)?s?|suggest(?:ion)?s?|some|for me|to|get|compare|"
    r"what is|what's|which|should i|do you have|is there|any|new|price of|prices of|price for|options?|"
    r"of|in stock|deals?|offers?|please find|thanks|thank you)\b",
    re.IGNORECASE,
)
_NON_PRODUCT = {"know", "talk", "chat", "learn", "understand", "help", "ask", "question", "something", "anything",
                "thing", "things", "it", "this", "that", "you", "idea", "ideas", "advice", "info", "information",
                "tips", "go", "see", "do", "make", "be", "have", "sleep", "eat", "work", "tell", "say", "how", "why",
                "what", "who", "when", "where", "is", "are", "was", "can", "your", "my", "time", "today", "now",
                "more", "else", "other", "one", "ones", "and", "or", "with", "without", "on", "at", "from", "about",
                "we", "they", "he", "she", "him", "her", "them", "us", "our", "there", "here", "yes", "no", "not",
                "really", "very", "just", "also", "too", "so", "but", "if", "then", "will", "would", "could",
                "should", "did", "does", "done", "use", "using", "try", "money", "spend", "save", "pay", "free",
                "under", "below", "around", "budget", "euro", "euros", "dollars", "price", "cheap", "expensive",
                "back", "again", "lot", "lots", "much", "many", "few", "please", "okay", "ok", "hi", "hello"}

SYSTEM_PROMPT = """You are the intent classifier of "AI Shop Assistant", a shopping assistant app.
Return ONLY a JSON object:
{"kind": "chat" | "research" | "schedule" | "answer",
 "query": "<short product search terms, English, no budget words; empty string for chat>",
 "category": "<electronics|fashion|home|beauty|sports|toys|grocery|other or null>",
"budget_max": <number or null>, "budget_min": <number or null; "over 500" is a minimum, never budget_max>,
 "currency": "<ISO code>",
 "must_have": ["<feature>", ...], "brands": ["<brand>", ...], "exclude_brands": ["<brand>", ...],
 "followup": null | {"type": "refine"|"best"|"compare"|"cheapest"|"top_rated"|"fastest"|"detail"|"feature"|
                             "price"|"stock"|"delivery"|"track"|"rated"|"feedback",
                     "refs": [<1-based result ranks the user refers to>], "feature": "<asked feature or null>",
                     "change": "cheaper"|"budget"|"brands"|"exclude"|"must_have"|"more"|"premium"|null},
 "schedule": null | {"title": "<short>", "prompt": "<what to do each run>",
                     "frequency": "daily"|"weekly"|"custom", "time_of_day": "HH:MM",
                     "days_of_week": [0-6, 0=Sunday], "cron_expression": null}}
kind=research when the message is about a product the user may want to buy, compare or price-check
  (a product name or category, a brand, a model number, a budget, "find / buy / best / compare ...").
  Only PHYSICAL products qualify. "query" is the product phrase ONLY: no "I want", "only", "looking for", no
  country / city ("in Morocco"), no budget; fix obvious typos ("Facia Logan" -> "Dacia Logan", "iphon" ->
  "iphone"). People, places and abstract words ("girls", "women", "kids", "love", "news", "movies", "music",
  "jobs", "weather", houses / apartments) are NOT products: kind=chat. Broad discovery without a product
  ("latest and best products", "what should I buy") is kind=chat that asks which category.
kind=schedule when the user asks for something recurring (every day / week / morning, remind me...).
kind=chat for greetings, thanks, small talk, questions about the assistant, and general questions with no
  product in them. When unsure, use chat.
Criticism or doubt about the assistant's own previous answer ("not logical", "why do you recommend the one
  with no reviews", "that's wrong") is NOT a product query: never kind=research for it (see Follow-ups).
Follow-ups: you may get the conversation's previous research (its intent and its ranked results).
- The user refines it ("cheaper options", "under 30 euro", "other brands", "not Sony", "from Camelbak",
  "bigger", "2 liter", "in black", "with a bite valve", "more options", "and in black?", "what about 2L?"):
  kind=research with the FULL previous intent merged with the change (keep the previous query = same product),
  followup={"type":"refine","change":...}. "cheaper": budget_max a bit below the current results' prices.
- The user asks about the results ("which one is best", "compare top 2", "what's the cheapest", "best rated",
  "tell me more about the second one", "#2", "is it waterproof", "what size", "how much is it", "in stock?",
  "delivery time?"): kind=answer with followup type best|compare|cheapest|top_rated|fastest|detail|feature|
  price|stock|delivery, refs = the ranks referred to ("it" = rank 1 unless the previous turn was about another).
- The user criticises or questions your previous answer ("not logical", "why do you recommend ...", "that's
  wrong", "makes no sense", "the second has no rating"): kind=answer with followup type=feedback (needs previous
  results; otherwise kind=chat). NEVER kind=research for it.
- "show only rated products": kind=answer, followup type=rated.
- "track price" / "alert me when it drops": kind=answer, followup type=track.
- A different product than the previous research: a normal kind=research (no followup)."""


# ------------------------------------------------------------------ helpers
def normalize_query(query: str) -> str:
    q = _FILLER.sub(" ", query.lower())
    q = re.sub(r"[^\w\s-]", " ", q)
    q = re.sub(r"(?<!\w)-|-(?!\w)", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def cache_key(intent: Intent, country: str | None) -> str:
    highest = int(intent.budget_max) if intent.budget_max else ""
    key = f"{normalize_query(intent.query)}|max={highest}|{(country or '').upper()}"
    extra = [f"{name}={','.join(sorted(v.lower() for v in vals))}"
             for name, vals in (("b", intent.brands), ("m", intent.must_have), ("x", intent.exclude_brands)) if vals]
    if intent.location and (intent.location.country or intent.location.city):
        extra.append("loc=" + (intent.location.city or intent.location.country or "").lower())
    if intent.budget_min:
        extra.append(f"min={int(intent.budget_min)}")
    if intent.stores:
        extra.append("s=" + ",".join(sorted(s.lower() for s in intent.stores)))
    return "|".join([key, *extra])  # refinements ("other brands", "in black") never reuse the plain search


def set_mode(intent: Intent) -> Intent:
    """Fill `intent.mode` ('specific' = one named product, 'broad' = a category) from the query. Additive:
    an intent that already carries a mode from the LLM / an older row keeps working either way."""
    if intent.kind in ("research", "schedule", "answer"):
        intent.mode = relevance.query_mode(intent.query, intent.brands)
    return intent


def search_terms(intent: Intent) -> str:
    """What the store agents search for: the product plus the brand / must-have refinements not already in it
    ("hydration bladder" + brands [Camelbak] + must_have [2L] -> "Camelbak hydration bladder 2L").

    The user's country is NEVER part of the keywords: it already decides which stores are asked, and sending it
    ("pc gamer in morocco") makes stores return Morocco-themed junk. Conversational filler goes too."""
    q = relevance.clean_search_text(intent.query, intent.country).strip() or intent.query.strip()
    low = q.lower()
    brands = [b for b in intent.brands[:2] if b.lower() not in low]
    extras = [m for m in intent.must_have[:3] if m.lower() not in low and not m.lower().startswith("without ")]
    return " ".join([*brands, q, *extras]).strip()


def _singulars(tok: str) -> tuple[str, ...]:
    out = [tok]
    if tok.endswith("ies"):
        out.append(tok[:-3] + "y")
    if tok.endswith("es"):
        out.append(tok[:-2])
    if tok.endswith("s"):
        out.append(tok[:-1])
    return tuple(out)


_CAT_LOOKUP = {w: cat for cat, words in _CATEGORIES.items() for w in words}


def _is_model_token(tok: str) -> bool:
    if not (re.search(r"\d", tok) and re.search(r"[a-z]", tok, re.I)) or len(tok) < 2 or len(tok) > 20:
        return False
    return not _NOT_MODEL.match(tok)


class Signals:
    """Everything the rule-based classifier noticed in a message."""

    def __init__(self, text: str):
        self.text = text
        low = text.lower()
        self.tokens = [t.strip("'-") for t in _TOKEN.findall(low)]
        self.categories: list[str] = []
        self.brands: list[str] = []
        self.models: list[str] = []
        self.units: list[str] = []
        for phrase, cat in _PHRASES.items():
            if re.search(rf"\b{re.escape(phrase)}s?\b", low):
                self.categories.append(cat)
        for i, tok in enumerate(self.tokens):
            prev = self.tokens[i - 1] if i else ""
            cat = next((_CAT_LOOKUP[s] for s in _singulars(tok) if s in _CAT_LOOKUP), None)
            if cat:
                self.categories.append(cat)
            elif tok in _AMBIGUOUS and (prev in _DETERMINERS or prev in _BRAND_LOOKUP or prev in _LINES
                                        or prev in _CAT_LOOKUP):
                self.categories.append(_AMBIGUOUS[tok])
            elif tok in _AMBIG_PLURAL_OK:
                self.categories.append(next((_AMBIGUOUS[x] for x in _singulars(tok) if x in _AMBIGUOUS), "other"))
            if tok in _LINES:
                if tok in _LINE_STRONG or prev in _BRAND_LOOKUP or (i + 1 < len(self.tokens) and (
                        re.search(r"\d", self.tokens[i + 1]) or self.tokens[i + 1] in _LINE_SUFFIX)):
                    self.brands.append(_LINES[tok])
            if _UNIT.match(tok):
                self.units.append(tok)
            elif _is_model_token(tok):
                self.models.append(tok)
        for key, brand in _BRAND_LOOKUP.items():
            if re.search(rf"(?<![\w-]){re.escape(key)}(?![\w-])", low):
                if key in _AMBIGUOUS_BRANDS and not (self.categories or self.models or
                                                     re.search(rf"\b{re.escape(key)}\s+\w*\d", low)):
                    continue
                if brand not in self.brands:
                    self.brands.append(brand)
        self.budget_min, self.budget, self.currency_code = _limits(text)
        self.priced = self.budget is not None or self.budget_min is not None  # the message names a price limit
        verbs = {m.group(0).lower() for m in _SHOP_VERBS.finditer(text)}
        if verbs and verbs <= {"need", "want"} and _WANT_TO_DO.search(text):
            verbs = set()  # "I want to talk", "I need to sleep": not shopping
        self.shop_verb = bool(verbs)
        self.strong_verb = bool(verbs - {"need", "want"})

    @property
    def strong(self) -> bool:
        return bool(self.categories or self.brands or self.models or self.units)

    @property
    def category(self) -> str | None:
        return self.categories[0] if self.categories else None


def _limits(text: str) -> tuple[float | None, float | None, str | None]:
    """(minimum, maximum, currency code) the message names: "over 500$" -> (500, None, "USD")."""
    low, high, cur, rest = budget.read(text)
    code = _CURRENCY.get((cur or "").lower().rstrip("."))
    if high is None and (low is None or _BUDGET.search(rest)):
        high, other = _max_budget(rest)
        code = other or code
    if low is not None and high is not None and low >= high:
        high = None
    return low, high, code


def _max_budget(text: str) -> tuple[float | None, str | None]:
    m = _BUDGET.search(text)
    num = k = cur = None
    loose = m and m.group("kw").lower() in ("for", "around", "about", "within", "bis", "max", "maximum")
    if m and (m.group("cur1") or m.group("cur2") or not loose):
        num, k, cur = m.group("num"), m.group("k"), m.group("cur1") or m.group("cur2")
    else:
        a = _AMOUNT.search(text)
        if a:
            num, k, cur = a.group("num1") or a.group("num2"), a.group("k1") or a.group("k2"), \
                a.group("cur1") or a.group("cur2")
    if not num:
        return None, None
    value = parse_price(num)
    if value is not None and k:
        value *= 1000
    return value, _CURRENCY.get((cur or "").lower().rstrip("."))


def _strip_budget(text: str) -> str:
    t = _BUDGET.sub(" ", budget.read(text)[3])
    return _AMOUNT.sub(" ", t)


def chat_topic(message: str) -> str | None:
    """greeting | thanks | bye | how_are_you | about | help | ack, or None."""
    for topic, pat in _SMALL_TALK:
        if pat.search(message.strip()):
            return topic
    return None


def _content_words(query: str) -> list[str]:
    return [w for w in query.split() if w not in _NON_PRODUCT and not w.isdigit() and len(w) > 1]


def pretty(query: str) -> str:
    """'iphone 15 pro' -> 'iPhone 15 Pro', 'sony wh-1000xm5' -> 'Sony WH-1000XM5'."""
    words = query.split()
    out: list[str] = []
    for i, w in enumerate(words):
        low = w.lower()
        prev = words[i - 1].lower() if i else ""
        if low in _PRETTY:
            out.append(_PRETTY[low])
        elif _UNIT.match(low):
            out.append(low.upper() if re.search(r"(gb|tb|mb)$", low) else low)
        elif _is_model_token(low):
            out.append(w.upper())
        elif low in _LINE_SUFFIX and (prev in _LINES or prev in _BRAND_LOOKUP or re.search(r"\d", prev)
                                      or prev in _LINE_SUFFIX):
            out.append(low.upper() if low in ("se", "fe") else low.capitalize())
        elif low in _LINES or low in _BRAND_LOOKUP:
            out.append(low.capitalize())
        else:
            out.append(w)
    return " ".join(out)


def offer_title(query: str) -> str:
    p = pretty(query).strip() or query
    return p[0].upper() + p[1:] if p and p[0].islower() and not (len(p) > 1 and p[1].isupper()) else p


_EVERY = re.compile(r"\b(?:every|each)\s+(?:morning|evening|night|week|"
                    r"(?:|week|mon|tues|wednes|thurs|fri|satur|sun)day)\b|\bremind\s+me(?:\s+to)?\b|^\W*(?:daily|weekly)\b|\b(?:daily|weekly)\W*$"
                    r"|\bat\s+\d{1,2}(?::\d{2}(?:\s*(?:am|pm|h)\b)?|\s*(?:am|pm|h)\b)", re.IGNORECASE)
_ASK_ME = r"(?:(?:tell|notify|alert|inform|warn|ping|message|email|text)\s+me|let\s+me\s+know)"
_IF = r"(?:if|whether|when(?:ever)?|once|as\s+soon\s+as)"
_SAVED_TAIL = re.compile(rf"(?<=\w)[\s,;.!)-]*\b(?:(?:and|then|also|please)\s+)*{_ASK_ME}\b(?P<rest>.*)$",
                         re.IGNORECASE | re.DOTALL)
_SAVED_ASK = re.compile(rf"^\W*(?:please\s+)?{_ASK_ME}\s+{_IF}\s+", re.IGNORECASE)
_SAVED_LEAD = re.compile(rf"^\W*(?:please\s+)?"
                         rf"(?:check\s+(?:{_IF}\s+)?|(?:track|monitor|watch|follow)\s+(?=(?:the\s+)?price))?"
                         r"(?:(?:the\s+)?(?:current\s+)?prices?\s+(?:of|for)\s+)?", re.IGNORECASE)
_SAVED_DROPS = re.compile(r"\s+(?:drops?|falls?|goes\s+down|decreases?|changes?|"
                          r"(?:is|gets)\s+(?:lower|cheaper|reduced))"
                          r"(?=\s*(?:$|[.!]|under\b|below\b|to\b))", re.IGNORECASE)
_DROPS_TO = re.compile(r"\b(?:to|at|hits|reaches)\s*(?=[€$£₹]?\s*\d)", re.IGNORECASE)


def saved_request(prompt: str) -> str:
    """The product words (and the price limit) of a saved check, without the order around them: "Check the price of a
    salmon rod and tell me if it drops below 50 euros" -> "a salmon rod below 50 euros"."""
    text = _EVERY.sub(" ", prompt).strip()
    if text != prompt.strip():  # "every morning track ...": an order here, not "track pants"
        text = re.sub(r"^\W*(?:track|monitor|watch|follow)\s+", "", text, flags=re.I)
    if m := _SAVED_TAIL.search(text):
        rest = _DROPS_TO.sub("under ", m["rest"])
        limit = _BUDGET.search(rest)
        keep = limit.group(0) if limit and _limits(limit.group(0))[1] is not None else ""
        text = f"{text[:m.start()]} {keep}"
    asked = _SAVED_ASK.sub("", text)
    if asked != text:
        text = _DROPS_TO.sub("under ", _SAVED_DROPS.sub(" ", asked))
    text = " ".join(_SAVED_LEAD.sub("", text).split())
    return text if re.search(r"\w", text) else prompt


def _schedule_draft(text: str, query: str) -> ScheduleDraft:
    low = text.lower()
    days = [d for name, d in _DAYS.items() if name in low]
    if "weekday" in low:
        days = [1, 2, 3, 4, 5]
    freq = "weekly" if days or re.search(r"\bweek", low) else "daily"
    if freq == "weekly" and not days:
        days = [1]
    hh, mm = 9, 0
    if re.search(r"\bevening\b", low):
        hh = 18
    elif re.search(r"\bnight\b", low):
        hh = 21
    tm = re.search(r"\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm|h)?\b", text, re.I)
    if tm:
        hh, mm = int(tm.group(1)) % 24, int(tm.group(2) or 0)
        if (tm.group(3) or "").lower() == "pm" and hh < 12:
            hh += 12
        if (tm.group(3) or "").lower() == "am" and hh == 12:
            hh = 0
    return ScheduleDraft(title=(offer_title(query) or "Shopping check")[:60], prompt=text, frequency=freq,
                         time_of_day=f"{hh:02d}:{mm:02d}", days_of_week=days if freq == "weekly" else [])


# ------------------------------------------------------------------ rule-based classifier
_TOKEN_ANY = re.compile(r"[^\W\d_][\w'-]*|\d[\w.,-]*", re.UNICODE)


def looks_like_product(text: str, query: str, language: str = "en") -> bool:
    """A short noun phrase that isn't small talk: "argan oil", "olive oil 1L", "something for dry skin",
    "huile d'argan". Everything with 1-6 words, no question word in front, no pronoun / verb / small-talk word,
    and at least one real content word is treated as a product name (offered as research, never started)."""
    if language == "ar" or not query:
        return False
    words = [w.lower() for w in _TOKEN_ANY.findall(text)]
    if not 1 <= len(words) <= 5 or _QUESTION.match(text) or chat_topic(text):
        return False
    if any(w in _NOT_NOUN_PHRASE for w in words):
        return False
    content = [w for w in _content_words(query) if re.search(r"[^\W\d_]{3,}", w)]
    return bool(content)


def is_sentence(text: str, sig: "Signals | None" = None) -> bool:
    """Free text that talks to the assistant (pronouns, question words, negations, complaints) without a product
    signal (category / brand / model / unit / budget) and without an explicit request verb ("find", "buy", "looking
    for"...). Such a message is conversation, never a research offer built from its words."""
    sig = sig or Signals(text)
    if sig.strong or sig.priced:
        return False
    verbs = {m.group(0).lower() for m in _SHOP_VERBS.finditer(text)}
    if verbs - _WEAK_VERBS:
        return False
    words = [w.lower() for w in _TOKEN_ANY.findall(text)]
    return (len(words) > 4 and any(w in _TALK_MARKERS for w in words)
            and sum(1 for w in words if w in _TALK_PRONOUNS | _TALK_MARKERS) >= 2)


def rule_based(message: str, default_currency: str = "EUR", fix_typos: bool = True) -> Intent:
    """chat | research | schedule from the rules (the LLM-free path). `mode` is filled for research intents."""
    return set_mode(_vet(_rule_based(message, default_currency), message, fix_typos))


def _vet(intent: Intent, message: str, fix_typos: bool = True) -> Intent:
    """Smart product check on a rule-based research intent (app/core/product_lexicon.py): non-products ("girls")
    and discovery requests ("latest and best products") become chat (the chat turn then asks / suggests), and the
    query becomes the extracted product phrase ("I want only gtx 1060 ti GPU" -> "gtx 1060 ti gpu")."""
    if intent.kind != "research" or intent.followup:
        return intent
    from app.core import product_lexicon as lex

    try:
        an = lex.analyze(message, intent.language or "en", fix_typos=fix_typos)
    except Exception:  # noqa: BLE001 - the vetting must never break the chat
        log.exception("product vetting failed")
        return intent
    if an.action in ("clarify", "discover"):
        return Intent(kind="chat", query=message, currency=intent.currency, language=intent.language)
    ex = an.extraction
    if ex.verdict == "empty" or (an.action == "none" and not ex.phrase and lex.is_location_only(message)):
        # nothing left once the wrappers / places / fillers are stripped ("In Morocco"): there is NO product, and the
        # whole message is never used as one (it is a place, a filler or a wrapper)
        return Intent(kind="chat", query=message, currency=intent.currency, language=intent.language)
    if an.action == "research" and ex.phrase:
        intent.query = ex.phrase
        intent.category = ex.category or intent.category
        intent.brands = list(dict.fromkeys([*intent.brands, *ex.brands]))
    return intent


def _rule_based(message: str, default_currency: str = "EUR") -> Intent:
    from app.core import lang as lang_mod

    text = message.strip()
    language = lang_mod.detect(text)
    sig = Signals(text)
    currency = sig.currency_code or default_currency
    base = {"currency": currency, "budget_max": sig.budget, "budget_min": sig.budget_min,
            "category": sig.category, "brands": sig.brands,
            "language": language}

    def chat() -> Intent:
        return Intent(kind="chat", query=text, currency=currency, language=language)

    if not text:
        return chat()

    query_src = _strip_budget(text) if sig.priced else text
    sched = _SCHEDULE.search(text)
    if sched and (sig.strong or sig.priced or _SCHEDULE_ACTION.search(text)):
        q = _SCHEDULE.sub(" ", query_src)
        q = re.sub(r"\b(on|at|and|tell me|if|whether|check|track|monitor|watch|notify me|alert me|remind me|"
                   r"price|prices|is|are|drops?|goes|gets|cheaper|morning|evening|night|\d{1,2}(:\d{2})?\s*(am|pm|h)?)"
                   r"\b", " ", q, flags=re.I)
        query = normalize_query(q) or normalize_query(query_src) or text
        return Intent(kind="schedule", query=query, schedule=_schedule_draft(text, query), **base)

    if language in ("fr", "de", "es"):
        query_src = _FILLER_I18N.sub(" ", query_src)
    query = normalize_query(query_src)
    content = _content_words(query)
    topic = chat_topic(text)

    if not content:
        return chat()
    if topic and topic != "ack":
        # small talk wins unless the message clearly also asks for a product ("hi, I need a laptop")
        if topic not in ("meta", "confused", "bot") and sig.strong and (
                sig.shop_verb or sig.priced or sig.brands or sig.models):
            return Intent(kind="research", query=query, **base)
        return chat()
    if sig.strong:
        return Intent(kind="research", query=query, **base)
    if is_sentence(text, sig):
        return chat()  # a sentence / complaint / question about the assistant, not a product name
    if _QUESTION.match(text):
        # general question: only research with a clear shopping verb ("where can I buy ...", "what's the best ...")
        if sig.strong_verb:
            return Intent(kind="research", query=query, **base)
        return chat()
    if (sig.shop_verb or sig.priced) and language != "ar":
        return Intent(kind="research", query=query, **base)
    if looks_like_product(text, query, language):
        return Intent(kind="research", query=query, **base)
    return chat()


def _llm_safety_net(intent: Intent, message: str, fix_typos: bool = True) -> Intent:
    """The LLM's research query is checked like a rule-based one: people / abstract words are never researched and
    country words / wrappers do not stay in the product phrase."""
    from app.core import product_lexicon as lex

    try:
        ex = lex.extract_product(intent.query, language="en", fix_typos=fix_typos)
    except Exception:  # noqa: BLE001
        return intent
    if ex.verdict == "no":
        return Intent(kind="chat", query=message, currency=intent.currency, language=intent.language,
                      country=intent.country)
    if ex.verdict == "yes" and ex.phrase:
        intent.query = ex.phrase
    return intent


async def parse(message: str, *, history: list[dict] | None = None, currency: str = "EUR",
                country: str | None = None, context: "ConversationContext | None" = None,
                use_llm: bool = True, fix_typos: bool = True) -> Intent:
    """chat | research | schedule | answer. With a conversation `context` (previous research + results),
    follow-ups are understood: refinements become a research intent with followup.type == "refine",
    questions about the results become kind "answer" (see app/core/followup.py). `fix_typos` False: a saved text runs
    with nobody to say "I did not mean that", so no word is changed ("Salmon" is not the brand Salomon)."""
    from app.core import followup

    s = get_settings()
    if s.llm_is_hermes and (context.has_shop_text if context else history):
        use_llm = False  # Hermes has tools: it never gets shop page text (titles in earlier answers)
    if s.llm_enabled and use_llm:
        try:
            msgs = [{"role": "system", "content": SYSTEM_PROMPT}]
            block = context.llm_block() if context else ""
            if block:
                msgs.append({"role": "system", "content": "Conversation context:\n" + block})
            for h in (history or [])[-6:]:
                if h.get("role") in ("user", "assistant") and h.get("content"):
                    msgs.append({"role": h["role"], "content": h["content"][:500]})
            msgs.append({"role": "user", "content": message})
            data = llm.extract_json(await llm.complete(msgs, temperature=0, max_tokens=1500))
            if not data.get("currency"):
                data["currency"] = currency
            data["query"] = data.get("query") or ""
            intent = Intent.model_validate(data)
            intent.country = country
            base = context.base_intent if context else None
            if intent.kind == "answer":
                if not (context and context.results):
                    raise ValueError("answer without previous results")
                intent.followup = intent.followup or followup.FollowUp(type="best")
                intent.query = intent.query or (base.query if base else message)
                return set_mode(intent)
            if intent.followup and intent.followup.type != "refine":
                intent.followup = None
            if not intent.query.strip():
                if intent.kind != "chat":
                    from app.core import product_lexicon as lex

                    if lex.is_location_only(message) or lex.extract_product(message).verdict == "empty":
                        raise ValueError("no product in the message")  # a place / filler is never the product
                    intent.query = (base.query if base and intent.followup else "") or normalize_query(message) \
                        or message
                else:
                    intent.query = message
            if intent.kind == "schedule" and intent.schedule is None:
                intent.kind = "research"
            if intent.kind == "research" and not intent.followup:
                intent = _llm_safety_net(intent, message, fix_typos)
            return set_mode(intent)
        except Exception as e:  # noqa: BLE001 - always fall back, never fail the chat
            log.warning("LLM intent parsing failed, using rules: %s", e)
    intent = followup.detect(message, context) or rule_based(message, currency, fix_typos)
    intent.country = country
    set_mode(intent)
    if intent.language is None:
        from app.core import lang as lang_mod

        intent.language = lang_mod.detect(message)
    return intent
