from django.urls import path,include
from rest_framework.routers import DefaultRouter
from .views import ChatViewAPI

router=DefaultRouter()

app_name='nexora_ai'

router.register(r'',ChatViewAPI,basename='chat')

urlpatterns = [
    path('', include(router.urls)),
]