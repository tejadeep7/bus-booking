FROM python:3.12-slim
WORKDIR /app
# Copy the build context so an optional licensed hero.jpg is included when supplied.
COPY . .
ENV PORT=8000 DB_PATH=/data/booking.db
VOLUME /data
EXPOSE 8000
CMD ["python", "server.py"]
