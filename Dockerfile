FROM docker:cli
RUN apk add --no-cache python3
COPY app.py /app.py
EXPOSE 8899
CMD ["python3", "/app.py"]
