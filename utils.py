from bs4 import BeautifulSoup
import markdownify

# ---------- HTML to Markdown conversion ----------

def html_to_md(html_content: str) -> str:
    """
    Converts the main content of a Unitree HTML documentation page to Markdown.
    Targets known content containers used across the Unitree doc ecosystem.
    """
    soup = BeautifulSoup(html_content, 'html.parser')

    # Priority 1: 文档中心 article
    main_content = soup.find('article', id='unitree-preview')
    # Priority 2: 文档中心2
    if not main_content:
        main_content = soup.find('div', id='docCont')
    # Priority 3: 帮助中心
    if not main_content:
        main_content = soup.find('div', class_='article_wrapper')
    # Priority 4: GitHub README
    if not main_content:
        main_content = soup.find('article', class_='markdown-body entry-content container-lg')

    if main_content:
        return markdownify.markdownify(
            str(main_content),
            heading_style="ATX",
            # 关闭 `*` / `_` 转义，避免标题里的标识符（如 unitree_sdk2_python）
            # 被转成 unitree\_sdk2\_python，得到更接近原文的 Markdown。
            escape_asterisks=False,
            escape_underscores=False,
        )
    return None