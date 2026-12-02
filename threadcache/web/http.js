export function api(path, body) {
  return jsonRequest(path, body === undefined ? undefined : JSON.stringify(body));
}

export async function jsonRequest(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body,
  };
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error('无法连接推理服务');
  }
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error('服务未返回可读取的 JSON');
  }
  if (!response.ok) {
    const error = new Error(payload.message || '推理服务拒绝了操作');
    error.code = payload.error;
    throw error;
  }
  return payload;
}

export function download(name, payload) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = `${name}-trace.json`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
