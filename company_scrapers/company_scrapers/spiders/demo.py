import scrapy


class DemoSpider(scrapy.Spider):
    name = "demo"
    start_urls = ["data:text/html,%3Ctitle%3EExample%20Company%3C/title%3E"]

    def parse(self, response):
        yield {"name": response.css("title::text").get()}
