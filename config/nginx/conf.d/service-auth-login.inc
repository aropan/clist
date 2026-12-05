location @login {
  return 302 https://clist.by/login/?next=$service_login_next;
}
