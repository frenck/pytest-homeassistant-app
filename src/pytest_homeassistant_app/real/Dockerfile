FROM docker:29-dind

RUN apk add --no-cache dbus networkmanager socat
COPY NetworkManager.conf /etc/NetworkManager/
COPY connect.sh network.sh run.sh /

VOLUME /mnt/supervisor
EXPOSE 2375 2376

ENTRYPOINT ["/run.sh"]
