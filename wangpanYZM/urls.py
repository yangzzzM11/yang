"""
URL configuration for wangpanYZM project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path
from app import views

urlpatterns = [
    path('', views.index, name='index'),
    path('index/', views.index, name='index'),
    path('login/', views.login, name='login'),
    # register route removed (no local registration)
    path('containers/', views.containers, name='containers'),
    # 多参数路由放前面
    path('object_detail/<str:container_name>/<path:object_name>/', views.object_detail, name='object_detail'),
    path('download/<str:container_name>/<path:object_name>/', views.download, name='download'),
    path('delete_file/<str:container_name>/<path:object_name>/', views.delete_file, name='delete_file'),
    path('rename_file/<str:container_name>/<path:object_name>/', views.rename_file, name='rename_file'),
    path('preview_file/<str:container_name>/<path:object_name>/', views.preview_file, name='preview_file'),
    path('upload/<str:container_name>/', views.upload, name='upload'),
    path('create_container/', views.create_container, name='create_container'),
    path('delete_container/<str:container_name>/', views.delete_container, name='delete_container'),
    # 通用路由放最后
    path('objects/<str:data2>/', views.objects, name='objects'),
]