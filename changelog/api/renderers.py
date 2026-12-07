from rest_framework.renderers import BrowsableAPIRenderer


class AppBrowsableAPIRenderer(BrowsableAPIRenderer):
    template = "rest_framework/lablog_api.html"
