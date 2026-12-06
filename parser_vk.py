import hashlib
import json
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime
from bs4 import BeautifulSoup
import requests

# --- НАСТРОЙКИ ---
SITEMAP_URL = "https://dorss-market.com/sitemap.xml"
OUTPUT_FILE = "vk_feed.yml"  # Имя итогового файла для ВК
SHOP_NAME = "Dorss"
COMPANY_NAME = "Dorss Market"
SITE_URL = "https://dorss-market.com"
CRAWL_DELAY = 2.0  # Пауза между запросами из robots.txt (в секундах)

# Исключаем служебные разделы, чтобы парсить только товары
EXCLUDE_PATHS = (
    "/news/",
    "/articles/",
    "/blog/",
    "/brands/",
    "/info/",
    "/contacts/",
    "/delivery/",
    "/payment/",
    "/about/",
    "/stores/",
    "/akcii/",
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        " (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ru-RU,ru;q=0.9",
}

session = requests.Session()
session.headers.update(HEADERS)


def fetch_xml(url):
  resp = session.get(url, timeout=20)
  resp.raise_for_status()
  # Убираем namespace для удобного поиска тегов
  xml_text = re.sub(r'\sxmlns="[^"]+"', "", resp.text, count=1)
  return ET.fromstring(xml_text)


def collect_urls_from_sitemap(sitemap_url, visited=None):
  if visited is None:
    visited = set()
  if sitemap_url in visited:
    return []
  visited.add(sitemap_url)

  urls = []
  try:
    root = fetch_xml(sitemap_url)
  except Exception as e:
    print(f"[Ошибка sitemap] {sitemap_url}: {e}")
    return urls

  # Если это индексный sitemap (ссылается на другие xml)
  for loc in root.findall(".//sitemap/loc"):
    if loc.text:
      time.sleep(1)
      urls.extend(collect_urls_from_sitemap(loc.text.strip(), visited))

  # Если это обычный sitemap со страницами
  for loc in root.findall(".//url/loc"):
    if loc.text:
      u = loc.text.strip()
      path = urllib.parse.urlparse(u).path.lower()
      # Оставляем только глубокие URL каталога (обычно /catalog/razdel/tovar/)
      if (
          path.count("/") >= 3
          and not any(ex in path for ex in EXCLUDE_PATHS)
          and not path.endswith((".jpg", ".png", ".pdf"))
      ):
        urls.append(u)

  return list(dict.fromkeys(urls))


def extract_json_ld_product(soup):
  """Ищет структурированные данные товара (стандарт 1С-Битрикс)."""
  for script in soup.find_all("script", type="application/ld+json"):
    try:
      data = json.loads(script.string or "")
      items = data if isinstance(data, list) else [data]
      for item in items:
        if item.get("@type") == "Product":
          return item
    except Exception:
      continue
  return None


def parse_product_page(url):
  resp = session.get(url, timeout=20)
  if resp.status_code != 200:
    return None

  soup = BeautifulSoup(resp.text, "html.parser")
  ld = extract_json_ld_product(soup)

  # 1. Название товара
  name = None
  if ld and ld.get("name"):
    name = str(ld["name"]).strip()
  if not name:
    h1 = soup.find("h1")
    if h1:
      name = h1.get_text(" ", strip=True)
  if not name:
    return None

  # 2. Цена и наличие
  price = 0
  available = True

  if ld and "offers" in ld:
    offers = ld["offers"]
    if isinstance(offers, list):
      offers = offers[0] if offers else {}
    raw_price = offers.get("price") or offers.get("lowPrice")
    if raw_price:
      price = int(float(str(raw_price).replace(" ", "").replace(",", ".")))
    avail_str = str(offers.get("availability", ""))
    if "OutOfStock" in avail_str:
      available = False

  # Запасной поиск цены в мета-тегах или верстке
  if price <= 0:
    meta_price = soup.find("meta", itemprop="price") or soup.find(
        "meta", property="product:price:amount"
    )
    if meta_price and meta_price.get("content"):
      digits = re.sub(r"[^\d.]", "", meta_price["content"])
      if digits:
        price = int(float(digits))

  if price <= 0:
    # Это страница раздела/категории, а не товар — пропускаем
    return None

  # 3. Картинка
  picture = ""
  if ld and ld.get("image"):
    img = ld["image"]
    picture = img[0] if isinstance(img, list) else str(img)
  if not picture:
    og_img = soup.find("meta", property="og:image")
    if og_img and og_img.get("content"):
      picture = og_img["content"].strip()
  if picture and picture.startswith("/"):
    picture = SITE_URL + picture
  if not picture:
    return None

  # 4. Категория из хлебных крошек
  category = "Спортивное питание"
  breadcrumbs = soup.select(
      "[itemtype*='BreadcrumbList'] [itemprop='name'], .breadcrumb a,"
      " .bx-breadcrumb-item span"
  )
  crumbs = [
      b.get_text(strip=True)
      for b in breadcrumbs
      if b.get_text(strip=True)
      not in ("Главная", "Каталог", name)
  ]
  if crumbs:
    category = crumbs[-1]

  # 5. Описание
  description = ""
  if ld and ld.get("description"):
    description = BeautifulSoup(
        str(ld["description"]), "html.parser"
    ).get_text(" ", strip=True)
  if not description:
    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc and meta_desc.get("content"):
      description = meta_desc["content"].strip()

  # Стабильный ID товара на основе URL (чтобы ВК обновлял карточки, а не дублировал)
  offer_id = hashlib.md5(url.encode("utf-8")).hexdigest()[:12]

  return {
      "id": offer_id,
      "url": url,
      "name": name[:255],
      "price": price,
      "available": available,
      "picture": picture,
      "category": category[:100],
      "description": description[:3000],
  }


def generate_yml(products, filename):
  yml_catalog = ET.Element(
      "yml_catalog", date=datetime.now().strftime("%Y-%m-%d %H:%M")
  )
  shop = ET.SubElement(yml_catalog, "shop")

  ET.SubElement(shop, "name").text = SHOP_NAME
  ET.SubElement(shop, "company").text = COMPANY_NAME
  ET.SubElement(shop, "url").text = SITE_URL

  currencies = ET.SubElement(shop, "currencies")
  ET.SubElement(currencies, "currency", id="RUR", rate="1")

  # Собираем уникальные категории
  categories_map = {}
  categories_el = ET.SubElement(shop, "categories")
  for p in products:
    cat_name = p["category"]
    if cat_name not in categories_map:
      cat_id = str(len(categories_map) + 1)
      categories_map[cat_name] = cat_id
      ET.SubElement(categories_el, "category", id=cat_id).text = cat_name

  offers_el = ET.SubElement(shop, "offers")
  for p in products:
    offer = ET.SubElement(
        offers_el,
        "offer",
        id=p["id"],
        available="true" if p["available"] else "false",
    )
    ET.SubElement(offer, "url").text = p["url"]
    ET.SubElement(offer, "price").text = str(p["price"])
    ET.SubElement(offer, "currencyId").text = "RUR"
    ET.SubElement(offer, "categoryId").text = categories_map[p["category"]]
    ET.SubElement(offer, "picture").text = p["picture"]
    ET.SubElement(offer, "name").text = p["name"]
    if p["description"]:
      ET.SubElement(offer, "description").text = p["description"]

  tree = ET.ElementTree(yml_catalog)
  ET.indent(tree, space="  ", level=0)
  tree.write(filename, encoding="utf-8", xml_declaration=True)


def main():
  print("1. Собираем ссылки из sitemap.xml...")
  urls = collect_urls_from_sitemap(SITEMAP_URL)
  print(f"Найдено кандидатов на товары: {len(urls)}")

  products = []
  for idx, url in enumerate(urls, 1):
    try:
      item = parse_product_page(url)
      if item:
        products.append(item)
        print(
            f"[{idx}/{len(urls)}] OK: {item['name']} — {item['price']} руб."
        )
      else:
        print(f"[{idx}/{len(urls)}] Пропущено (не товар): {url}")
    except Exception as e:
      print(f"[{idx}/{len(urls)}] Ошибка на {url}: {e}")

    time.sleep(CRAWL_DELAY)

  # Защита от перезаписи пустым файлом при сбое
  if len(products) > 0:
    generate_yml(products, OUTPUT_FILE)
    print(f"Готово! Сохранено {len(products)} товаров в {OUTPUT_FILE}")
  else:
    print("Товары не найдены, старый фид оставлен без изменений.")


if __name__ == "__main__":
  main()