import { getApps, initializeApp } from "firebase/app";
import { getAuth } from "firebase/auth";
import { getFirestore } from "firebase/firestore";
import { getFunctions } from "firebase/functions";
import { getStorage } from "firebase/storage";

const firebaseConfig = {
  apiKey: "AIzaSyANwUmb9E1gcN0sDXVUIhGXlwMdluQ46Hc",
  authDomain: "my-iot-edc76.firebaseapp.com",
  projectId: "my-iot-edc76",
  storageBucket: "my-iot-edc76.firebasestorage.app",
  messagingSenderId: "1009560911800",
  appId: "1:1009560911800:web:d6e8b9cc64e7a4ac1b594d"
};

// Initialize Firebase only if it hasn't been initialized
const app =
  getApps().length === 0 ? initializeApp(firebaseConfig) : getApps()[0];

export const auth = getAuth(app);
export const db = getFirestore(app);
export const storage = getStorage(app);
export const functions = getFunctions(app);

// if (process.env.NODE_ENV === "development") {
//   connectAuthEmulator(auth, "http://localhost:9099");
//   connectFirestoreEmulator(db, "localhost", 8080);
//   connectStorageEmulator(storage, "localhost", 9199);
//   connectFunctionsEmulator(functions, "localhost", 5001);
// }

export default app;
