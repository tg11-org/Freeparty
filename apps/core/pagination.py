from __future__ import annotations

from django.core.paginator import Page, Paginator
from django.http import HttpRequest


def paginate_queryset(request: HttpRequest, queryset, per_page: int = 20, page_param: str = "page") -> Page:
    paginator = Paginator(queryset, per_page)
    page_number = request.GET.get(page_param, "1")
    return paginator.get_page(page_number)
