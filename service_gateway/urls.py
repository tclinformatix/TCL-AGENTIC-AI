from django.urls import path

from .views import EventView, PingView

app_name = 'service_gateway'

urlpatterns = [
    path('ping/', PingView.as_view(), name='ping'),
    path('events/', EventView.as_view(), name='events'),
]
