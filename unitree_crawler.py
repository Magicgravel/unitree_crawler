import yaml
from doc_center_crawler import DocCenterCrawler

class UnitreeCrawler:
    def __init__(self, config: dict):
        self.config = config
        output_dir = config.get("output_dir", "./output")
        self.documentation_center_crawler = DocCenterCrawler(
            output_dir=output_dir
        )

    def run(self):
        """Run all crawlers based on config."""
        for key, url in self.config.items():
            if key == "output_dir":
                continue
            if 'documentation_center' in key and url:
                print(f"\nProcessing documentation_center: {url}")
                self.documentation_center_crawler.process(url)


if __name__ == "__main__":
    with open("config.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    print(f"Config: {config}")

    crawler = UnitreeCrawler(config)
    crawler.run()