package io.github.try2love.codexbridge;
import android.app.*;
import android.content.*;
import com.google.firebase.FirebaseApp;
import com.google.firebase.messaging.FirebaseMessaging;
public final class FirebaseBootstrap {
 public static void enable(MainActivity app){
  if(FirebaseApp.initializeApp(app)==null){app.message("This app build has no Firebase project configured.");return;}
  TaskNotifications.createChannel(app,"tasks");
  FirebaseMessaging.getInstance().setAutoInitEnabled(true);
  FirebaseMessaging.getInstance().getToken().addOnSuccessListener(token->{app.getSharedPreferences("bridge",0).edit().putString("fcmToken",token).apply();app.registerPushToken();}).addOnFailureListener(e->app.message("Could not register for push notifications. Check Google Play services and your network connection."));
 }
}
