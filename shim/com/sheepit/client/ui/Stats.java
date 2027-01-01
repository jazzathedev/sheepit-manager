package com.sheepit.client.ui;

/**
 * Stands in for the SheepIt client's class of the same name. The client's text
 * mode never
 * prints the project counts it receives, so this prints them for manager.py to
 * read.
 *
 * Build from the repo root: javac --release 21 -g:none
 * shim/com/sheepit/client/ui/Stats.java
 * manager.py skips it if the installed client's own Stats class has changed
 * shape.
 */
public class Stats {
    private final int remainingFrame;
    private final long pointsEarned;
    private final int pointsEarnedSession;
    private final int renderableProject;
    private final int waitingProject;
    private final int connectedMachine;

    public Stats(int remainingFrame, long pointsEarned, int pointsEarnedSession,
            int renderableProject, int waitingProject, int connectedMachine) {
        this.remainingFrame = remainingFrame;
        this.pointsEarned = pointsEarned;
        this.pointsEarnedSession = pointsEarnedSession;
        this.renderableProject = renderableProject;
        this.waitingProject = waitingProject;
        this.connectedMachine = connectedMachine;
        System.out.print("\n@projects " + renderableProject + " " + waitingProject + "\n");
    }

    public int getRemainingFrame() {
        return remainingFrame;
    }

    public long getPointsEarned() {
        return pointsEarned;
    }

    public int getPointsEarnedSession() {
        return pointsEarnedSession;
    }

    public int getRenderableProject() {
        return renderableProject;
    }

    public int getWaitingProject() {
        return waitingProject;
    }

    public int getConnectedMachine() {
        return connectedMachine;
    }
}
