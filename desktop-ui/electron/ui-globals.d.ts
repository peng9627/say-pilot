interface SayPilotBridge {
  invoke(command: string, payload?: unknown): Promise<any>;
  onBridgeEvent(callback: (payload: any) => void): () => void;
  onWindowCommand(callback: (command: string) => void): () => void;
}

interface Window {
  __SAY_PILOT__?: SayPilotBridge;
}
