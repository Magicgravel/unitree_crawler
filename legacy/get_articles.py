# requirements: bs4 markdownify selenium pyyaml
# usage: python get_articles.py -c path/to/category.yaml -o path/to/output_dir

from html_to_md import html_to_md
import os
import argparse
from time import sleep
import yaml
from selenium import webdriver

if __name__ == "__main__":
    default_category_file = os.path.join(os.path.dirname(__file__), "a2.yaml")
    default_output_dir = os.path.join(os.path.dirname(__file__), "../output")
    
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--category_file', type=str, default=default_category_file, help='Path to the category YAML file')
    parser.add_argument('-o', '--output_dir', type=str, default=default_output_dir, help='Output directory for articles')
    args = parser.parse_args()
    
    category = {}
    with open(args.category_file, "r", encoding="utf-8") as f:
        category = yaml.safe_load(f)
        # print(category)
    
    # 遍历category字典，获取所有链接
    links = {}
    def extract_links(d, parent_keys=[]):
        for k, v in d.items():
            if isinstance(v, dict):
                extract_links(v, parent_keys + [k])
            elif isinstance(v, str) and v.startswith("http"):
                links["-".join(parent_keys[1:] + [k])] = v
    extract_links(category)
    # print(links)
    
    options = webdriver.EdgeOptions()
    options.headless = True
    browser = webdriver.Chrome(options=options)
    
    for title, content in links.items():
        if title.strip().endswith("--- IGNORE ---"):
            continue
        if content.strip() == "" or content == None:
            continue
        
        url = content.split("|")[0].strip()
        if not url.startswith("http"):
            print(f"Invalid URL for {title}, skipping...")
            continue
        
        # Create output directory if not exists
        cat_dir = os.path.join(args.output_dir)
        os.makedirs(cat_dir, exist_ok=True)
        
        # Skip if file already exists
        file_path = os.path.join(cat_dir, f"{title}.md")
        if os.path.exists(file_path):
            print(f"File {title}.md already exists, skipping...")
            continue
        
        print(f"Processing article: {title} from {url}")
        
        # 获取html文本内容
        browser.get(url)
        sleep(2)  # 等待页面加载
        html = browser.page_source
        
        # 转换为markdown格式
        md_content = html_to_md(html)
        
        # Save markdown file
        with open(file_path, "w", encoding="utf-8") as md_file:
            md_file.write(f'此文档链接: {url}\n{md_content}')
        print(f"Saved to {title}.md")
        sleep(0.5)  # 避免请求过快
    
    browser.quit()