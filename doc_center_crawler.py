import os
import re
from time import sleep
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from utils import html_to_md

class DocCenterCrawler:
    """Crawls the Unitree documentation center to extract all articles as Markdown."""

    BASE_URL = "https://support.unitree.com"

    def __init__(self, output_dir: str = "./output", headless: bool = True):
        self.output_dir = output_dir
        self.headless = headless
        self.browser = None

    def _init_browser(self):
        """Initialize a headless Chrome browser."""
        options = webdriver.ChromeOptions()
        if self.headless:
            options.add_argument("--headless")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--window-size=1920,1080")
        # Use a common user-agent to avoid being blocked
        options.add_argument(
            "user-agent=Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        self.browser = webdriver.Chrome(options=options)

    def _close_browser(self):
        if self.browser:
            self.browser.quit()
            self.browser = None

    def _wait_for_page(self, timeout: int = 10):
        """Wait for the page body to be present (React rendered)."""
        try:
            WebDriverWait(self.browser, timeout).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
        except Exception:
            pass
        sleep(2)  # Extra wait for React rendering

    def _sanitize_filename(self, name: str) -> str:
        """Remove characters unsafe for file names."""
        return re.sub(r'[\\/*?:"<>|]', "_", name).strip()

    # ---- Step 1: Extract product links from the documentation centre main page ----

    def _extract_product_links(self, main_url: str) -> dict:
        """
        Load the main documentation centre page and return a dict mapping
        product-category -> list of (product_name, product_url).
        Example: {'通用人形机器人': [('G1 SDK 开发指南', 'https://...'), ...], ...}
        """
        print(f"[*] Loading documentation centre main page: {main_url}")
        self.browser.get(main_url)
        self._wait_for_page()

        # Click through product cards to find links.
        # The main page renders product cards as clickable divs.
        # After clicking a product card, a new page loads with sidebar navigation.
        # We'll collect all unique /home/zh/... paths.

        products = {}  # category_name -> [(product_name, full_url)]

        # Strategy: Find all elements that could be product links.
        # In the MUI layout, product cards are divs with class containing 'css-1var91p'
        # or similar. Each card's text is the product name.
        # We need to find the associated links. Since it's a React SPA,
        # the navigation is handled by JS. Instead, we parse the page source
        # and look for patterns that indicate product routes.

        # Approach: Use the known URL patterns from the category.yaml as seed,
        # but also try to discover new ones by examining the page.

        # Get all links on the page that point to /home/zh/
        page_source = self.browser.page_source
        soup = BeautifulSoup(page_source, 'html.parser')

        # Collect all <a> tags with href pointing to /home/zh/
        found_links = set()
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/home/zh/' in href:
                full_url = urljoin(self.BASE_URL, href)
                found_links.add(full_url)

        # Also extract from React router data embedded in the page
        # Look for JavaScript objects containing route info
        scripts = soup.find_all('script')
        for script in scripts:
            if script.string:
                # Match patterns like "/home/zh/G1_developer/about_G1"
                matches = re.findall(r'/home/zh/[\w/_-]+', script.string)
                for m in matches:
                    found_links.add(urljoin(self.BASE_URL, m))

        if found_links:
            print(f"    Found {len(found_links)} product page links in HTML source")
        else:
            print("    No direct links found in HTML, trying Selenium-based discovery...")
            found_links = self._discover_links_via_selenium(main_url)

        # Categorize links by product category using known naming conventions
        category_map = {
            'G1': '通用人形机器人', 'H1': '通用人形机器人', 'H2': '通用人形机器人',
            'R1': '通用人形机器人', 'G1-D': '通用人形机器人',
            'Go2': '四足机器人', 'B2': '四足机器人', 'Go2-W': '四足机器人',
            'A2': '四足机器人', 'Go1': '四足机器人', 'B1': '四足机器人',
            'Z1': '机械臂',
            'L1': '感知', 'L2': '感知',
        }

        for url in found_links:
            # Extract product name from URL
            path = urlparse(url).path
            parts = path.split('/')
            # URL pattern: /home/zh/{product_code}/{section}
            product_code = parts[-2] if len(parts) >= 2 else ""
            section = parts[-1] if len(parts) >= 1 else ""

            # Try to determine category
            category = None
            for code_key, cat_name in category_map.items():
                if code_key.lower() in product_code.lower():
                    category = cat_name
                    break
            if category is None:
                # Try other heuristics
                if 'developer' in product_code.lower() or 'developer' in section.lower():
                    category = '四足机器人'  # Default for older format
                elif 'arm' in product_code.lower() or 'z1' in product_code.lower():
                    category = '机械臂'
                elif 'motor' in product_code.lower():
                    category = '组件'
                elif 'lidar' in product_code.lower() or 'slam' in product_code.lower():
                    category = '感知'
                else:
                    category = '通用人形机器人'  # Default

            if category not in products:
                products[category] = []

            # Generate a display name
            display_name = section.replace('_', ' ').replace('-', ' ')
            # Check if this link is already present
            if not any(url == u for _, u in products[category]):
                products[category].append((display_name, url))

        # Also discover article links from product pages
        product_links = {}
        for cat, items in products.items():
            for name, url in items:
                if url not in product_links:
                    product_links[url] = name

        # Store for later use
        self._product_categories = products
        return product_links

    def _discover_links_via_selenium(self, main_url: str) -> set:
        """Use Selenium to click around and discover product page URLs."""
        found_links = set()

        # Find all clickable product cards
        # The main page has product cards under category sections
        # Each card is a div containing a span with the product name
        try:
            # Look for product card containers
            cards = self.browser.find_elements(By.CSS_SELECTOR, "[class*='css-1var91p']")
            if not cards:
                cards = self.browser.find_elements(By.CSS_SELECTOR, ".MuiStack-root")
        except Exception:
            cards = []

        print(f"    Found {len(cards)} potential product cards")

        for i, card in enumerate(cards[:30]):  # Limit to avoid too many clicks
            try:
                # Get the text to identify the product
                text = card.text.strip()
                if not text or len(text) < 2:
                    continue

                # Try to click the card
                card.click()
                sleep(1.5)

                current_url = self.browser.current_url
                if '/home/zh/' in current_url:
                    found_links.add(current_url)
                    print(f"    Discovered: {current_url}")

                # Go back
                self.browser.get(main_url)
                self._wait_for_page()
            except Exception:
                continue

        print(f"    Total discovered links: {len(found_links)}")
        return found_links

    # ---- Step 2: Extract article links from a product page ----

    def _extract_article_links(self, product_url: str) -> list:
        """
        Load a product documentation page and extract all article links
        from the sidebar navigation.
        Returns a list of (article_title, article_url).
        """
        print(f"  [>] Loading product page: {product_url}")
        self.browser.get(product_url)
        self._wait_for_page()

        page_source = self.browser.page_source
        soup = BeautifulSoup(page_source, 'html.parser')

        article_links = []

        # Method 1: Find all <a> tags with href containing '/home/zh/'
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/home/zh/' in href:
                full_url = urljoin(self.BASE_URL, href)
                title = a.get_text(strip=True)
                if title and len(title) > 1:
                    article_links.append((title, full_url))

        # Method 2: Extract from JS embedded data
        if not article_links:
            scripts = soup.find_all('script')
            for script in scripts:
                if script.string:
                    matches = re.findall(
                        r'(?:path|href|link|url)["\']?\s*:\s*["\'](/home/zh/[\w/_-]+)["\']',
                        script.string
                    )
                    for m in matches:
                        full_url = urljoin(self.BASE_URL, m)
                        article_links.append((m.split('/')[-1], full_url))

        # Method 3: Find menu-item divs and try to click them via Selenium
        if not article_links:
            article_links = self._discover_articles_via_sidebar(product_url)

        # Deduplicate
        seen_urls = set()
        unique_links = []
        for title, url in article_links:
            if url not in seen_urls:
                seen_urls.add(url)
                unique_links.append((title, url))

        print(f"    Found {len(unique_links)} article links")
        return unique_links

    def _discover_articles_via_sidebar(self, product_url: str) -> list:
        """Use Selenium to discover article links from the sidebar navigation."""
        article_links = []

        try:
            # Find menu items in the sidebar
            menu_items = self.browser.find_elements(By.CSS_SELECTOR, ".menu-item")
            if not menu_items:
                # Try alternative selectors
                menu_items = self.browser.find_elements(
                    By.CSS_SELECTOR, "[class*='menu-item'], [class*='child-menu'] div"
                )

            if not menu_items:
                # Try finding all clickable sidebar elements
                sidebar = self.browser.find_elements(
                    By.CSS_SELECTOR, "[class*='css-1fz1un7'] div"
                )
                menu_items = sidebar

            print(f"    Found {len(menu_items)} potential sidebar items")

            for i, item in enumerate(menu_items[:100]):
                try:
                    text = item.text.strip()
                    if not text or len(text) < 2:
                        continue

                    # Try clicking the item
                    item.click()
                    sleep(1)

                    current_url = self.browser.current_url
                    if '/home/zh/' in current_url and current_url != product_url:
                        article_links.append((text, current_url))
                        print(f"      Discovered article: {text}")

                    # Navigate back to the product page
                    self.browser.get(product_url)
                    self._wait_for_page()
                except Exception:
                    continue
        except Exception as e:
            print(f"    Sidebar discovery error: {e}")

        return article_links

    # ---- Step 3: Crawl an article and convert to Markdown ----

    def _crawl_article(self, title: str, url: str, category: str) -> str | None:
        """
        Load an article page, convert to Markdown, and save to file.
        Returns the file path if successful, None otherwise.
        """
        safe_title = self._sanitize_filename(title)
        safe_category = self._sanitize_filename(category)

        # Build output path: output_dir/category/article_title.md
        cat_dir = os.path.join(self.output_dir, safe_category)
        os.makedirs(cat_dir, exist_ok=True)

        file_path = os.path.join(cat_dir, f"{safe_title}.md")
        if os.path.exists(file_path):
            print(f"      [skip] Already exists: {file_path}")
            return file_path

        print(f"      [fetch] {title} <- {url}")

        try:
            self.browser.get(url)
            sleep(1.5)  # Wait for content to render
            html = self.browser.page_source

            md_content = html_to_md(html)
            if not md_content:
                print(f"      [warn] No main content found for: {title}")
                return None

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(f"# {title}\n\n")
                f.write(f"此文档链接: {url}\n\n")
                f.write(md_content)

            print(f"      [saved] {file_path}")
            return file_path
        except Exception as e:
            print(f"      [error] Failed to crawl {title}: {e}")
            return None

    # ---- Main process method ----

    def process(self, url: str):
        """
        Main entry point: crawl the documentation centre at `url`,
        extract all product links, articles, and save them as Markdown.
        """
        print(f"\n{'='*60}")
        print(f"DocCenterCrawler starting")
        print(f"Target URL: {url}")
        print(f"Output dir: {self.output_dir}")
        print(f"{'='*60}\n")

        self._init_browser()
        try:
            # Step 1: Extract product page links from the main page
            product_links = self._extract_product_links(url)

            # if not product_links:
            #     print("[!] No product links found. Trying fallback methods...")
            #     product_links = self._fallback_product_links()

            print(f"\n[*] Total product pages to crawl: {len(product_links)}")

            # Step 2 & 3: For each product, extract articles and crawl them
            total_articles = 0
            for product_url, product_name in product_links.items():
                print(f"\n--- Product: {product_name} ---")

                # Determine category from stored data
                category = "未分类"
                if hasattr(self, '_product_categories'):
                    for cat, items in self._product_categories.items():
                        if any(product_url == u for _, u in items):
                            category = cat
                            break

                article_links = self._extract_article_links(product_url)

                if not article_links:
                    # The product URL itself might be a single article
                    print("    No sidebar articles found, treating page itself as article")
                    self._crawl_article(product_name, product_url, category)
                    total_articles += 1
                    continue

                for article_title, article_url in article_links:
                    self._crawl_article(article_title, article_url, category)
                    total_articles += 1
                    sleep(0.3)  # Rate limiting

            print(f"\n{'='*60}")
            print(f"Crawl complete! Total articles saved: {total_articles}")
            print(f"{'='*60}")

        finally:
            self._close_browser()

    def _fallback_product_links(self) -> dict:
        """
        Fallback: use known product URL patterns from the Unitree documentation
        structure when auto-discovery fails.
        """
        print("    Using known URL patterns as fallback...")
        known_products = {
            # 通用人形机器人
            "https://support.unitree.com/home/zh/G1_developer/about_G1": "G1 SDK 开发指南",
            "https://support.unitree.com/home/zh/H1_developer/about_H1": "H1 SDK 开发指南",
            # 四足机器人
            "https://support.unitree.com/home/zh/Go2_developer/quick_development": "Go2 SDK 开发指南",
            "https://support.unitree.com/home/zh/B2_developer/about_B2": "B2 SDK 开发指南",
            "https://support.unitree.com/home/zh/developer/about_Go2": "Go2 旧版开发指南",
            # 机械臂
            "https://support.unitree.com/home/zh/Z1_developer/about_Z1": "Z1 SDK 开发指南",
            # 组件
            "https://support.unitree.com/home/zh/Dex3_1_developer/about_Dex3_1": "Dex3-1 SDK开发指南",
            # 感知
            "https://support.unitree.com/home/zh/L1_developer/about_L1": "L1 SDK 开发指南",
            "https://support.unitree.com/home/zh/L2_developer/about_L2": "L2 SDK 开发指南",
        }

        # Also add Go2 sub-pages
        go2_subs = [
            ("Go2 产品介绍", "https://support.unitree.com/home/zh/developer/about_Go2"),
            ("Go2 操作指南-获取SDK", "https://support.unitree.com/home/zh/developer/Obtain%20SDK"),
            ("Go2 快速开始", "https://support.unitree.com/home/zh/Go2_developer/quick_development"),
            ("Go2 底层运动开发", "https://support.unitree.com/home/zh/Go2_developer/basic_motion_routine"),
            ("Go2 关节电机顺序", "https://support.unitree.com/home/zh/Go2_developer/joint_motor_sequence"),
        ]
        for name, url in go2_subs:
            known_products[url] = name

        # Also add G1 sub-pages
        g1_subs = [
            ("G1 产品介绍", "https://support.unitree.com/home/zh/G1_developer/about_G1"),
            ("G1 常见问题", "https://support.unitree.com/home/zh/G1_developer/FAQ"),
            ("G1 遥控说明", "https://support.unitree.com/home/zh/G1_developer/remote_control"),
            ("G1 获取SDK", "https://support.unitree.com/home/zh/G1_developer/get_sdk"),
            ("G1 SDK快速开发", "https://support.unitree.com/home/zh/G1_developer/quick_development"),
            ("G1 底层运动参考例程", "https://support.unitree.com/home/zh/G1_developer/basic_motion_routine"),
            ("G1 关节电机顺序", "https://support.unitree.com/home/zh/G1_developer/joint_motor_sequence"),
            ("G1 DDS通信接口", "https://support.unitree.com/home/zh/G1_developer/dds_services_interface"),
            ("G1 底层服务接口", "https://support.unitree.com/home/zh/G1_developer/basic_services_interface"),
            ("G1 高层运动服务接口", "https://support.unitree.com/home/zh/G1_developer/sport_services_interface"),
            ("G1 SLAM导航服务接口", "https://support.unitree.com/home/zh/G1_developer/slam_navigation_services_interface"),
            ("G1 激光雷达例程", "https://support.unitree.com/home/zh/G1_developer/lidar_Instructions"),
            ("G1 深度相机例程", "https://support.unitree.com/home/zh/G1_developer/depth_camera_instruction"),
            ("G1 ROS2通信例程", "https://support.unitree.com/home/zh/G1_developer/ros2_communication_routine"),
            ("G1 DDS通信例程", "https://support.unitree.com/home/zh/G1_developer/dds_communication_routine"),
            ("G1 手臂控制例程", "https://support.unitree.com/home/zh/G1_developer/arm_control_routine"),
            ("G1 Dex3-1灵巧手开发", "https://support.unitree.com/home/zh/G1_developer/dexterous_hand"),
            ("G1 遥控器数据结构", "https://support.unitree.com/home/zh/G1_developer/remote_control_data"),
        ]
        for name, url in g1_subs:
            known_products[url] = name

        print(f"    Using {len(known_products)} fallback product links")
        return known_products