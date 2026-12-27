# OCI Always Free VM Provisioner

GitHub Actions로 매 15분마다 최대 13분 30초간 **90초(+0~10초 지터) 간격**으로 OCI `VM.Standard.A1.Flex` (`2 OCPU / 12GB` ↔ `1 OCPU / 6GB` 교대) 생성을 자동 시도합니다.

- 모든 OCI 인증 정보·OCID·SSH 공개키·Slack 웹훅은 GitHub Encrypted Secrets에만 보관되며 코드와 로그에 출력되지 않습니다.
- 테넌시(하위 컴파트먼트 포함) 내 활성 `VM.Standard.A1.Flex` 사용량을 매 회차 합산해 Always Free 한도(`2 OCPU / 12GB`) 이내의 후보만 시도하며, 잔여 한도가 부족하면 과금을 막기 위해 자동 중단합니다.
- `launch_instance` 성공 후 실제 `RUNNING` 상태를 확인한 뒤 Slack 완료 알림을 보내고 워크플로우를 자동 비활성화합니다.
- 목표 인스턴스(`pingme-arm`)가 이미 존재하면 Slack 알림 1회 발송 후 워크플로우를 자동 비활성화합니다.
- `429 TooManyRequests` 발생 시 지수 백오프(`180초 → 360초 → 최대 600초`)를 실제로 대기한 뒤 종료하여 `concurrency` 락으로 다음 실행이 쿨다운 중 조기 실행되지 않도록 보장합니다.
