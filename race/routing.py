from django.urls import path
from . import consumers

websocket_urlpatterns = [
    path('ws/parking/', consumers.ParkingConsumer.as_asgi()),
    # legacy routes kept to avoid import/runtime errors in old code paths
    path('ws/lobby/', consumers.LobbyConsumer.as_asgi()),
    path('ws/street/<str:street>/', consumers.StreetConsumer.as_asgi()),
    path('ws/race/<int:race_id>/', consumers.RaceConsumer.as_asgi()),
    path('ws/quality/<int:race_id>/', consumers.QualityConsumer.as_asgi()),
    path('ws/circle/<int:circle_id>/', consumers.CircleConsumer.as_asgi()),
    path('ws/chat/<int:room_id>/', consumers.ChatConsumer.as_asgi()),
]
