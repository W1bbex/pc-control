#pragma once

template <typename SerialPort>
void logCommandMetadata(SerialPort& port, const char* action, const char* id) {
  const char* loggedAction = action;
  for (const char* ch = action; *ch; ++ch) {
    if ((*ch < 'A' || *ch > 'Z') && *ch != '_') {
      loggedAction = "[invalid]";
      break;
    }
  }
  port.print("COMMAND: ");
  port.print(loggedAction);
  port.print(" id=");
  port.println(id);
}
