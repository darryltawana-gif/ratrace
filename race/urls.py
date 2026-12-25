from django.urls import path
from . import views

urlpatterns = [
    path('pin/', views.pin_unlock, name='pin_unlock'),
    path('', views.home, name='home'),
    path('parking/', views.parking_live, name='parking_live'),
    path('parking/state/', views.parking_state_api, name='parking_state_api'),
    path('parking/spot/<int:spot_id>/toggle/', views.parking_toggle_spot, name='parking_toggle_spot'),
    path('parking/presence/', views.parking_presence, name='parking_presence'),
    path('parking/presence/list/', views.parking_presence_api, name='parking_presence_api'),
    path('icon-<int:size>.png', views.icon_png, name='icon'),
    path('sw.js', views.sw_js),
    path('manifest.json', views.manifest),
]
