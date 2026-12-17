const LOSE_SECRET_MESSAGE =
  '임시 비밀번호를 아직 전달하지 않았다면 닫기 전에 복사하세요. 닫으면 화면에서 다시 볼 수 없습니다. 닫을까요?'

/**
 * 한 번만 보이는 임시 비밀번호가 화면에 있을 때 Esc나 X로 닫으려 하면 한 번 묻는다.
 * 비밀번호가 없으면 묻지 않고 true를 돌려준다.
 */
export function confirmDiscardSecret(isSecretShown: boolean): boolean {
  return !isSecretShown || window.confirm(LOSE_SECRET_MESSAGE)
}
