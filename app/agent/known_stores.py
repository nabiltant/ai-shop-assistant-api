"""Well-known stores per country: the FALLBACK when the Hermes scout returns nothing or errors.

They are registered as `candidate` markets only (never active): the probing / promotion pipeline decides which of
them really work. Each entry: (name, domain, kind, search URL with {q}, categories). `kind` is "local"; global
stores are handled by the "*" markets. Only domains that are known to exist are listed, a wrong search URL just
makes the probe fail (the market then ends up blocked, nothing is shown to users).
"""

from app.core import device_fetch, regions

# (name, domain, search_url_template, categories)
_S = tuple[str, str, str, str]

KNOWN: dict[str, list[_S]] = {
    "MA": [
        ("Avito", "avito.ma", "https://www.avito.ma/fr/maroc?q={q}", "classifieds, cars, used"),
        ("Jumia", "jumia.ma", "https://www.jumia.ma/catalog/?q={q}", "marketplace, electronics, fashion"),
        ("Electroplanet", "electroplanet.ma", "https://www.electroplanet.ma/catalogsearch/result/?q={q}",
         "electronics, home"),
        ("Marjane", "marjane.ma", "https://www.marjane.ma/catalogsearch/result/?q={q}", "supermarket, home"),
        ("Kitea", "kitea.com", "https://www.kitea.com/catalogsearch/result/?q={q}", "furniture, home"),
        ("Hmall", "hmall.ma", "https://www.hmall.ma/catalogsearch/result/?q={q}", "electronics, home"),
        ("Bricoma", "bricoma.ma", "https://www.bricoma.ma/catalogsearch/result/?q={q}", "diy, home"),
        ("Decathlon", "decathlon.ma", "https://www.decathlon.ma/search/?query={q}", "sports, fashion"),
        ("Zara", "zara.com", "https://www.zara.com/ma/fr/search?searchTerm={q}", "fashion"),
    ],
    "US": [
        ("Best Buy", "bestbuy.com", "https://www.bestbuy.com/site/searchpage.jsp?st={q}", "electronics"),
        ("Walmart", "walmart.com", "https://www.walmart.com/search?q={q}", "general, home, grocery"),
        ("Target", "target.com", "https://www.target.com/s?searchTerm={q}", "general, home, kids"),
        ("Newegg", "newegg.com", "https://www.newegg.com/p/pl?d={q}", "electronics, computers"),
        ("Home Depot", "homedepot.com", "https://www.homedepot.com/s/{q}", "diy, home"),
        ("Costco", "costco.com", "https://www.costco.com/CatalogSearch?keyword={q}", "general, home"),
        ("Craigslist", "craigslist.org", "https://www.craigslist.org/search/sss?query={q}", "classifieds, used"),
    ],
    "CA": [
        ("Best Buy Canada", "bestbuy.ca", "https://www.bestbuy.ca/en-ca/search?search={q}", "electronics"),
        ("Canadian Tire", "canadiantire.ca", "https://www.canadiantire.ca/en/search-results.html?q={q}",
         "general, auto, home"),
        ("Walmart Canada", "walmart.ca", "https://www.walmart.ca/search?q={q}", "general, grocery"),
        ("Kijiji", "kijiji.ca", "https://www.kijiji.ca/b-canada/{q}/k0l0", "classifieds, used"),
    ],
    "GB": [
        ("Argos", "argos.co.uk", "https://www.argos.co.uk/search/{q}/", "general, electronics, home"),
        ("Currys", "currys.co.uk", "https://www.currys.co.uk/search?q={q}", "electronics"),
        ("John Lewis", "johnlewis.com", "https://www.johnlewis.com/search?search-term={q}", "home, fashion"),
        ("Very", "very.co.uk", "https://www.very.co.uk/e/q/{q}.end", "fashion, home"),
        ("Gumtree", "gumtree.com", "https://www.gumtree.com/search?search_category=all&q={q}",
         "classifieds, used, cars"),
    ],
    "FR": [
        ("Leboncoin", "leboncoin.fr", "https://www.leboncoin.fr/recherche?text={q}", "classifieds, cars, used"),
        ("Fnac", "fnac.com", "https://www.fnac.com/SearchResult/ResultList.aspx?Search={q}", "electronics, culture"),
        ("Darty", "darty.com", "https://www.darty.com/nav/recherche?text={q}", "electronics, appliances"),
        ("Cdiscount", "cdiscount.com", "https://www.cdiscount.com/search/10/{q}.html", "marketplace, general"),
        ("Boulanger", "boulanger.com", "https://www.boulanger.com/resultats?tr={q}", "electronics, appliances"),
    ],
    "DE": [
        ("Kleinanzeigen", "kleinanzeigen.de", "https://www.kleinanzeigen.de/s-{q}/k0", "classifieds, used, cars"),
        ("Idealo", "idealo.de", "https://www.idealo.de/preisvergleich/MainSearchProductCategory.html?q={q}",
         "price comparison"),
        ("Cyberport", "cyberport.de", "https://www.cyberport.de/?DEEP=2E01&q={q}", "electronics"),
        ("Notebooksbilliger", "notebooksbilliger.de", "https://www.notebooksbilliger.de/produkte/{q}",
         "electronics, computers"),
        ("Otto", "otto.de", "https://www.otto.de/suche/{q}/", "general, fashion, home"),
    ],
    "ES": [
        ("PcComponentes", "pccomponentes.com", "https://www.pccomponentes.com/buscar/?query={q}",
         "electronics, computers"),
        ("El Corte Ingles", "elcorteingles.es", "https://www.elcorteingles.es/search-nwx/1/?s={q}", "general"),
        ("Wallapop", "wallapop.com", "https://es.wallapop.com/app/search?keywords={q}", "classifieds, used"),
        ("Fnac Espana", "fnac.es", "https://www.fnac.es/SearchResult/ResultList.aspx?Search={q}",
         "electronics, culture"),
    ],
    "IT": [
        ("Unieuro", "unieuro.it", "https://www.unieuro.it/online/?q={q}", "electronics"),
        ("ePRICE", "eprice.it", "https://www.eprice.it/search?q={q}", "electronics"),
        ("Subito", "subito.it", "https://www.subito.it/annunci-italia/vendita/usato/?q={q}", "classifieds, used"),
    ],
    "NL": [
        ("Bol", "bol.com", "https://www.bol.com/nl/nl/s/?searchtext={q}", "marketplace, general"),
        ("Coolblue", "coolblue.nl", "https://www.coolblue.nl/zoeken?query={q}", "electronics"),
        ("Marktplaats", "marktplaats.nl", "https://www.marktplaats.nl/q/{q}/", "classifieds, used"),
    ],
    "BE": [
        ("Bol", "bol.com", "https://www.bol.com/be/nl/s/?searchtext={q}", "marketplace, general"),
        ("Coolblue", "coolblue.be", "https://www.coolblue.be/nl/zoeken?query={q}", "electronics"),
    ],
    "PT": [
        ("Worten", "worten.pt", "https://www.worten.pt/search?query={q}", "electronics"),
        ("OLX Portugal", "olx.pt", "https://www.olx.pt/ads/q-{q}/", "classifieds, used"),
    ],
    "PL": [
        ("Allegro", "allegro.pl", "https://allegro.pl/listing?string={q}", "marketplace, general"),
        ("Media Expert", "mediaexpert.pl", "https://www.mediaexpert.pl/search?query[querystring]={q}", "electronics"),
        ("OLX Poland", "olx.pl", "https://www.olx.pl/oferty/q-{q}/", "classifieds, used"),
    ],
    "TR": [
        ("Trendyol", "trendyol.com", "https://www.trendyol.com/sr?q={q}", "marketplace, fashion"),
        ("Hepsiburada", "hepsiburada.com", "https://www.hepsiburada.com/ara?q={q}", "marketplace, electronics"),
        ("Sahibinden", "sahibinden.com", "https://www.sahibinden.com/arama?query_text={q}",
         "classifieds, cars, used"),
    ],
    "AE": [
        ("Noon", "noon.com", "https://www.noon.com/uae-en/search/?q={q}", "marketplace, general"),
        ("Amazon.ae", "amazon.ae", "https://www.amazon.ae/s?k={q}", "marketplace, general"),
        ("Sharaf DG", "sharafdg.com", "https://uae.sharafdg.com/?q={q}", "electronics"),
        ("Dubizzle", "dubizzle.com", "https://dubai.dubizzle.com/search/?keyword={q}", "classifieds, cars, used"),
    ],
    "SA": [
        ("Noon", "noon.com", "https://www.noon.com/saudi-en/search/?q={q}", "marketplace, general"),
        ("Amazon.sa", "amazon.sa", "https://www.amazon.sa/s?k={q}", "marketplace, general"),
        ("Extra", "extra.com", "https://www.extra.com/en-sa/search/?text={q}", "electronics"),
        ("Jarir", "jarir.com", "https://www.jarir.com/sa-en/catalogsearch/result/?q={q}", "electronics, books"),
    ],
    "EG": [
        ("Jumia Egypt", "jumia.com.eg", "https://www.jumia.com.eg/catalog/?q={q}", "marketplace, general"),
        ("Noon", "noon.com", "https://www.noon.com/egypt-en/search/?q={q}", "marketplace, general"),
        ("Amazon.eg", "amazon.eg", "https://www.amazon.eg/s?k={q}", "marketplace, general"),
        ("2B", "2b.com.eg", "https://2b.com.eg/en/catalogsearch/result/?q={q}", "electronics"),
    ],
    "DZ": [
        ("Ouedkniss", "ouedkniss.com", "https://www.ouedkniss.com/s/1?keywords={q}", "classifieds, cars, used"),
        ("Jumia Algeria", "jumia.dz", "https://www.jumia.dz/catalog/?q={q}", "marketplace, general"),
    ],
    "TN": [
        ("Tunisianet", "tunisianet.com.tn", "https://www.tunisianet.com.tn/recherche?controller=search&s={q}",
         "electronics, computers"),
        ("Mytek", "mytek.tn", "https://www.mytek.tn/catalogsearch/result/?q={q}", "electronics"),
        ("Tayara", "tayara.tn", "https://www.tayara.tn/ads/c/?q={q}", "classifieds, used"),
    ],
    "NG": [
        ("Jumia Nigeria", "jumia.com.ng", "https://www.jumia.com.ng/catalog/?q={q}", "marketplace, general"),
        ("Konga", "konga.com", "https://www.konga.com/search?search={q}", "marketplace, general"),
    ],
    "KE": [
        ("Jumia Kenya", "jumia.co.ke", "https://www.jumia.co.ke/catalog/?q={q}", "marketplace, general"),
    ],
    "ZA": [
        ("Takealot", "takealot.com", "https://www.takealot.com/all?qsearch={q}", "marketplace, general"),
        ("Incredible Connection", "incredible.co.za", "https://www.incredible.co.za/catalogsearch/result/?q={q}",
         "electronics"),
    ],
    "IN": [
        ("Flipkart", "flipkart.com", "https://www.flipkart.com/search?q={q}", "marketplace, general"),
        ("Croma", "croma.com", "https://www.croma.com/searchB?q={q}", "electronics"),
        ("Reliance Digital", "reliancedigital.in", "https://www.reliancedigital.in/search?q={q}", "electronics"),
        ("OLX India", "olx.in", "https://www.olx.in/items/q-{q}", "classifieds, used"),
    ],
    "BR": [
        ("Mercado Livre", "mercadolivre.com.br", "https://lista.mercadolivre.com.br/{q}", "marketplace, general"),
        ("Magazine Luiza", "magazineluiza.com.br", "https://www.magazineluiza.com.br/busca/{q}/",
         "electronics, home"),
        ("Americanas", "americanas.com.br", "https://www.americanas.com.br/busca/{q}", "general"),
    ],
    "MX": [
        ("Mercado Libre", "mercadolibre.com.mx", "https://listado.mercadolibre.com.mx/{q}", "marketplace, general"),
        ("Liverpool", "liverpool.com.mx", "https://www.liverpool.com.mx/tienda?s={q}", "general, fashion"),
        ("Coppel", "coppel.com", "https://www.coppel.com/SearchDisplay?searchTerm={q}", "general, home"),
    ],
    "AR": [
        ("Mercado Libre", "mercadolibre.com.ar", "https://listado.mercadolibre.com.ar/{q}",
         "marketplace, general"),
        ("Fravega", "fravega.com", "https://www.fravega.com/l/?keyword={q}", "electronics, home"),
    ],
    "AU": [
        ("JB Hi-Fi", "jbhifi.com.au", "https://www.jbhifi.com.au/search?q={q}", "electronics"),
        ("Kogan", "kogan.com", "https://www.kogan.com/au/shop/?q={q}", "general, electronics"),
        ("Gumtree Australia", "gumtree.com.au", "https://www.gumtree.com.au/s-{q}/k0", "classifieds, used"),
    ],
    "JP": [
        ("Rakuten", "rakuten.co.jp", "https://search.rakuten.co.jp/search/mall/{q}/", "marketplace, general"),
        ("Yodobashi", "yodobashi.com", "https://www.yodobashi.com/?word={q}", "electronics"),
        ("Kakaku", "kakaku.com", "https://kakaku.com/search_results/{q}/", "price comparison"),
    ],
    "CH": [
        ("Digitec", "digitec.ch", "https://www.digitec.ch/en/search?q={q}", "electronics"),
        ("Galaxus", "galaxus.ch", "https://www.galaxus.ch/en/search?q={q}", "marketplace, general"),
        ("Ricardo", "ricardo.ch", "https://www.ricardo.ch/en/s/{q}/", "classifieds, used"),
    ],
    "AT": [
        ("Willhaben", "willhaben.at", "https://www.willhaben.at/iad/kaufen-und-verkaufen/marktplatz?keyword={q}",
         "classifieds, used, cars"),
        ("Geizhals", "geizhals.at", "https://geizhals.at/?fs={q}", "price comparison"),
    ],
    "SE": [
        ("Blocket", "blocket.se", "https://www.blocket.se/annonser/hela_sverige?q={q}", "classifieds, used, cars"),
        ("Elgiganten", "elgiganten.se", "https://www.elgiganten.se/search?SearchTerm={q}", "electronics"),
        ("Prisjakt", "prisjakt.nu", "https://www.prisjakt.nu/search?search={q}", "price comparison"),
    ],
    "DK": [
        ("DBA", "dba.dk", "https://www.dba.dk/soeg/?soeg={q}", "classifieds, used"),
        ("Elgiganten", "elgiganten.dk", "https://www.elgiganten.dk/search?SearchTerm={q}", "electronics"),
    ],
    "NO": [
        ("Finn", "finn.no", "https://www.finn.no/bap/forsale/search.html?q={q}", "classifieds, used"),
        ("Elkjop", "elkjop.no", "https://www.elkjop.no/search?SearchTerm={q}", "electronics"),
    ],
    "IE": [
        ("DoneDeal", "donedeal.ie", "https://www.donedeal.ie/all?words={q}", "classifieds, used, cars"),
        ("Harvey Norman", "harveynorman.ie", "https://www.harveynorman.ie/catalogsearch/result/?q={q}",
         "electronics, home"),
    ],
    "GR": [
        ("Skroutz", "skroutz.gr", "https://www.skroutz.gr/search?keywords={q}", "price comparison, marketplace"),
        ("Plaisio", "plaisio.gr", "https://www.plaisio.gr/search?q={q}", "electronics"),
    ],
    "RO": [
        ("eMAG", "emag.ro", "https://www.emag.ro/search/{q}", "marketplace, general"),
        ("OLX Romania", "olx.ro", "https://www.olx.ro/oferte/q-{q}/", "classifieds, used"),
    ],
    "SN": [
        ("Jumia Senegal", "jumia.sn", "https://www.jumia.sn/catalog/?q={q}", "marketplace, electronics, fashion"),
        ("Expat-Dakar", "expat-dakar.com", "https://www.expat-dakar.com/recherche?q={q}", "classifieds, used"),
    ],
    "CI": [
        ("Jumia Cote d'Ivoire", "jumia.ci", "https://www.jumia.ci/catalog/?q={q}",
         "marketplace, electronics, fashion"),
    ],
    "GH": [
        ("Jumia Ghana", "jumia.com.gh", "https://www.jumia.com.gh/catalog/?q={q}", "marketplace, electronics"),
    ],
    "KW": [
        ("Noon", "noon.com", "https://www.noon.com/kuwait-en/search/?q={q}", "marketplace, general"),
        ("Xcite", "xcite.com", "https://www.xcite.com/catalogsearch/result/?q={q}", "electronics"),
    ],
    "QA": [
        ("Noon", "noon.com", "https://www.noon.com/qatar-en/search/?q={q}", "marketplace, general"),
        ("Lulu Hypermarket", "luluhypermarket.com", "https://www.luluhypermarket.com/en-qa/search?q={q}",
         "supermarket, general"),
    ],
    "JO": [
        ("Opensooq", "jo.opensooq.com", "https://jo.opensooq.com/en/find?term={q}", "classifieds, used"),
    ],
    "PK": [
        ("Daraz", "daraz.pk", "https://www.daraz.pk/catalog/?q={q}", "marketplace, general"),
        ("OLX Pakistan", "olx.com.pk", "https://www.olx.com.pk/items/q-{q}", "classifieds, used"),
    ],
    "BD": [
        ("Daraz", "daraz.com.bd", "https://www.daraz.com.bd/catalog/?q={q}", "marketplace, general"),
    ],
    "SG": [
        ("Shopee", "shopee.sg", "https://shopee.sg/search?keyword={q}", "marketplace, general"),
        ("Lazada", "lazada.sg", "https://www.lazada.sg/catalog/?q={q}", "marketplace, general"),
        ("Carousell", "carousell.sg", "https://www.carousell.sg/search/{q}", "classifieds, used"),
    ],
    "MY": [
        ("Shopee", "shopee.com.my", "https://shopee.com.my/search?keyword={q}", "marketplace, general"),
        ("Lazada", "lazada.com.my", "https://www.lazada.com.my/catalog/?q={q}", "marketplace, general"),
        ("Mudah", "mudah.my", "https://www.mudah.my/malaysia/all?q={q}", "classifieds, used"),
    ],
    "ID": [
        ("Tokopedia", "tokopedia.com", "https://www.tokopedia.com/search?q={q}", "marketplace, general"),
        ("Shopee", "shopee.co.id", "https://shopee.co.id/search?keyword={q}", "marketplace, general"),
        ("Bukalapak", "bukalapak.com", "https://www.bukalapak.com/products?search%5Bkeywords%5D={q}",
         "marketplace, general"),
    ],
    "TH": [
        ("Shopee", "shopee.co.th", "https://shopee.co.th/search?keyword={q}", "marketplace, general"),
        ("Lazada", "lazada.co.th", "https://www.lazada.co.th/catalog/?q={q}", "marketplace, general"),
    ],
    "VN": [
        ("Shopee", "shopee.vn", "https://shopee.vn/search?keyword={q}", "marketplace, general"),
        ("Tiki", "tiki.vn", "https://tiki.vn/search?q={q}", "marketplace, general"),
    ],
    "PH": [
        ("Shopee", "shopee.ph", "https://shopee.ph/search?keyword={q}", "marketplace, general"),
        ("Lazada", "lazada.com.ph", "https://www.lazada.com.ph/catalog/?q={q}", "marketplace, general"),
    ],
    "KR": [
        ("Coupang", "coupang.com", "https://www.coupang.com/np/search?q={q}", "marketplace, general"),
        ("Danawa", "danawa.com", "https://search.danawa.com/dsearch.php?query={q}", "price comparison"),
    ],
    "CL": [
        ("Mercado Libre", "mercadolibre.cl", "https://listado.mercadolibre.cl/{q}", "marketplace, general"),
        ("Falabella", "falabella.com", "https://www.falabella.com/falabella-cl/search?Ntt={q}", "general, fashion"),
    ],
    "CO": [
        ("Mercado Libre", "mercadolibre.com.co", "https://listado.mercadolibre.com.co/{q}",
         "marketplace, general"),
        ("Exito", "exito.com", "https://www.exito.com/s?q={q}", "general, supermarket"),
    ],
    "PE": [
        ("Mercado Libre", "mercadolibre.com.pe", "https://listado.mercadolibre.com.pe/{q}",
         "marketplace, general"),
    ],
    "NZ": [
        ("Trade Me", "trademe.co.nz", "https://www.trademe.co.nz/a/search?search_string={q}",
         "marketplace, classifieds"),
        ("Noel Leeming", "noelleeming.co.nz", "https://www.noelleeming.co.nz/search?q={q}", "electronics"),
    ],
}


def family(domain: str | None) -> str | None:
    """The store family / platform tag of a domain ("jumia", "magento", "avito" ...; None = generic extractor):
    the phone extractor that reads its search page (app/device/extractor.js, device_fetch.STORE_EXTRACTORS)."""
    return device_fetch.store_family(domain)


def is_known_host(host: str | None) -> bool:
    """A shop our own code knows: a store of KNOWN (any country) or a world shop (Amazon, eBay, AliExpress, Etsy). Not
    Google Shopping: it lists shops nobody checked. A store that an agent or a user added to the
    database is not enough."""
    h = (host or "").lower().removeprefix("www.")
    if device_fetch.family_of_host(h) in ("amazon", "ebay", "aliexpress") or h == "etsy.com":
        return True
    return any(h == d or h.endswith("." + d) for stores in KNOWN.values() for _name, d, _tpl, _cats in stores)


def known_stores(country: str, max_n: int = 25) -> list[dict]:
    """The fallback stores of one country in the shape `onboard.parse_stores` returns (all local, ships unknown
    except True: they are the country's own stores). Every entry is checked against the LOCAL rule
    (`regions.local_allowed`: its home country must be this country), and classifieds / used-goods sites carry
    `local_only: True` (home country only, never affinity / global: avito.ma, leboncoin.fr, kleinanzeigen.de ...)."""
    out = []
    c = (country or "").upper()
    for name, domain, tpl, cats in KNOWN.get(c, [])[:max_n]:
        if not regions.local_allowed(c, domain, categories=cats):
            continue  # a foreign store in this country's list: never registered as a local one
        out.append({"name": name, "domain": domain, "kind": "local", "tier": "local", "ships": True,
                    "template": tpl, "categories": cats, "home": None,
                    "local_only": regions.is_local_only(domain, cats), "family": family(domain)})
    return out
