# JMeter 5.6.3 on a slim JRE — the distributed load-testing harness.
# Build:  docker build -t kube-surge-gate/jmeter jmeter/
# Run:    docker run --rm -v $(pwd)/results:/results \
#           kube-surge-gate/jmeter -JTARGET_HOST=surge-service -JUSERS=1000
FROM eclipse-temurin:17-jre-jammy

ENV JMETER_VERSION=5.6.3 \
    JMETER_HOME=/opt/apache-jmeter-5.6.3 \
    PATH=/opt/apache-jmeter-5.6.3/bin:$PATH

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && curl -fsSL "https://archive.apache.org/dist/jmeter/binaries/apache-jmeter-${JMETER_VERSION}.tgz" -o /tmp/jmeter.tgz \
    && tar -xzf /tmp/jmeter.tgz -C /opt \
    && rm /tmp/jmeter.tgz

WORKDIR /tests
COPY surge-test.jmx surge-test.properties users.csv ./
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

RUN mkdir -p /results
VOLUME ["/results"]

ENTRYPOINT ["/entrypoint.sh"]
