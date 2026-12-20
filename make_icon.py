"""Создаёт icon.ico для сборки."""
from app import make_icon

img = make_icon(256)
img.save("icon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("icon.ico создан")
