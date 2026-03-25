#!/usr/bin/env python3
from openai import OpenAI

client = OpenAI()
for model in sorted(client.models.list().data, key=lambda m: m.id):
    print(model.id)
