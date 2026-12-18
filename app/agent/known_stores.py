"""Well-known stores per country: the FALLBACK when the Hermes scout returns nothing or errors.

They are registered as `candidate` markets only (never active): the probing / promotion pipeline decides which of
them really work. Each entry: (name, domain, kind, search URL with {q}, categories). `kind` is "local"; global
stores are handled by the "*" markets. Only domains that are known to exist are listed, a wrong search URL just
makes the probe fail (the market then ends up blocked, nothing is shown to users).
"""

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
}


def known_stores(country: str, max_n: int = 25) -> list[dict]:
    """The fallback stores of one country in the shape `onboard.parse_stores` returns (all local, ships unknown
    except True: they are the country's own stores)."""
    out = []
    for name, domain, tpl, cats in KNOWN.get((country or "").upper(), [])[:max_n]:
        out.append({"name": name, "domain": domain, "kind": "local", "ships": True, "template": tpl,
                    "categories": cats})
    return out
