function loginNext(r) {
  return encodeURIComponent(`${r.variables.scheme}://${r.variables.host}${r.variables.request_uri}`);
}

export default { loginNext };
