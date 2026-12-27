{{- define "model-address" -}}
{{- $gateway := .Values.gateway }}
{{- $url := urlParse $gateway.settings.GATEWAY_MODEL_URL }}
{{- $named := regexFind ":[0-9]+$" $url.host }}
{{- $port := trimPrefix ":" $named | default (eq $url.scheme "https" | ternary "443" "80") }}
{{- $host := trimSuffix $named $url.host }}
{{- if ne $port (toString $gateway.modelPort) }}
{{- fail (printf "GATEWAY_MODEL_URL has port %s, and gateway.modelPort opens only %v" $port $gateway.modelPort) }}
{{- end }}
{{- if and (regexMatch "^[0-9.]+$" $host) (ne $host $gateway.modelAddress) }}
{{- fail (printf "GATEWAY_MODEL_URL has the address %s, and gateway.modelAddress opens only %s" $host $gateway.modelAddress) }}
{{- end }}
{{- dict "scheme" $url.scheme "host" $host "port" $port "path" (trimSuffix "/" $url.path) | toJson }}
{{- end }}
