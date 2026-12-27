{{- define "locked-down" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: [ALL]
{{- end }}

{{- define "gateway-container" -}}
image: {{ .Values.gateway.image }}
resources: {{ toJson .Values.gateway.resources }}
securityContext:
  {{- include "locked-down" . | nindent 2 }}
{{- end }}

{{- define "database-sign-in" -}}
- name: POSTGRES_PASSWORD
  valueFrom:
    secretKeyRef: {name: {{ . }}-password, key: POSTGRES_PASSWORD}
- name: GATEWAY_DATABASE_URL
  value: postgresql://{{ . }}:$(POSTGRES_PASSWORD)@postgres:5432/postgres?sslmode=disable
{{- end }}
