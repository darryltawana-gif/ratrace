from django.urls import path
from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('signup/', views.signup, name='signup'),
    path('candidate/setup/', views.candidate_setup, name='candidate_setup'),
    path('candidate/<int:candidate_id>/', views.candidate_public, name='candidate_public'),
    path('candidate/delete/', views.candidate_delete, name='candidate_delete'),
    path('candidates/<str:side>/', views.candidate_directory, name='candidate_directory'),
    path('community/', views.community, name='community'),
    path('community/<str:street>/', views.street_room, name='street_room'),
    path('community/<str:street>/send/', views.street_send, name='street_send'),
    path('community/<str:street>/delete/<int:message_id>/', views.street_delete, name='street_delete'),
    path('community/<str:street>/messages/', views.street_messages_api, name='street_messages_api'),
    path('community/<str:street>/heartbeat/', views.street_heartbeat, name='street_heartbeat'),
    path('community/<str:street>/presence/', views.street_presence_api, name='street_presence_api'),
    path('community/<str:street>/react/', views.street_react, name='street_react'),
    path('community/<str:street>/talk/<int:candidate_id>/', views.street_talk, name='street_talk'),
    path('voice/', views.student_voice, name='student_voice'),
    path('voice/delete/<int:voice_id>/', views.student_voice_delete, name='student_voice_delete'),
    path('push/subscribe/', views.push_subscribe, name='push_subscribe'),
    path('push/test/', views.push_test, name='push_test'),
    path('icon-<int:size>.png', views.icon_png, name='icon'),
    path('sw.js', views.sw_js),
    path('manifest.json', views.manifest),
]
