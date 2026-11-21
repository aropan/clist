location @login {
  return 302 https://clist.by/login/?next=$scheme://$host$request_uri;
}
