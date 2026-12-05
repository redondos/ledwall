{{- define "ledwall.fullname" -}}
{{- .Values.fullnameOverride | default "ledwall" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ledwall.labels" -}}
app.kubernetes.io/name: {{ include "ledwall.fullname" . }}
app.kubernetes.io/part-of: ledwall
{{- end -}}
